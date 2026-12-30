"""WAT-11 live: the authorized writer records a sample over HTTP under RLS, and the source
binding reader the salinity gate uses reads exactly what was written.

Needs PostgreSQL with all migrations (v312 included):
  TEST_DATABASE_URL        — a NOSUPERUSER/NOBYPASSRLS application role
  TEST_DATABASE_ADMIN_URL  — owner DSN, only to seed the project, the source and the binding.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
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
        for kind in ("pending", "unvalidated", "validated", "late", "clear"):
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
            elif kind in ("validated", "late"):
                taken = now - timedelta(days=1 if kind == "validated" else 5)
                pending = (await _post(client, source, _certified(taken, "4.6"))).json()
                act(tenant)
                await _post(client, source, {"approves_sample_id": pending["sample_id"]})
            cases[kind] = field
        expected = {
            "pending": "WATER_QUALITY_HAZARD_PENDING_APPROVAL",
            "unvalidated": "WATER_QUALITY_UNVALIDATED_HAZARD",
            "validated": "WATER_SALINITY_LIMIT_EXCEEDED",
            "late": "WATER_QUALITY_LATE_RESULT_UNRECONCILED",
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
            assert verdict["blocking_reasons"] == [expected[kind]], (kind, verdict)
            assert "decision" not in body
            assert runtime._salinity_blocker(proof) is not None
            [proof_verdict] = proof["source_verdicts"]
            assert proof_verdict["blocking_reasons"] == [expected[kind]], (kind, proof_verdict)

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
        correction = _certified(now - timedelta(days=3), "1.9")
        correction["corrects_sample_id"] = approved["sample_id"]
        corr = await _post(client, source, correction)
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


async def _insert_rows(admin, tenant, source, rows):
    """Rows as the writer shapes them: (sampled_at, quality, ec, evidence)."""
    await admin.executemany(
        "INSERT INTO irrigation_water_quality_samples"
        " (tenant_id, water_source_id, sampled_at, quality, ec_ds_m, evidence)"
        " VALUES ($1::uuid, $2::uuid, $3, $4, $5, $6::jsonb)",
        [(tenant, source, at, quality, ec, json.dumps(ev)) for at, quality, ec, ev in rows],
    )


def _plan_work(node):
    """Rows a plan node and its children read, produced or discarded, over all loops: the work
    of the query, the same on an idle and on a loaded machine."""
    loops = node["Actual Loops"]
    removed = sum(value for key, value in node.items() if key.startswith("Rows Removed"))
    own = (node["Actual Rows"] + removed) * loops
    return own + sum(_plan_work(child) for child in node.get("Plans", []))


async def _query_work(conn, sql, *args):
    [plan] = json.loads(
        await conn.fetchval(f"EXPLAIN (ANALYZE, TIMING OFF, COSTS OFF, FORMAT JSON) {sql}", *args)
    )
    return _plan_work(plan["Plan"])


def test_the_state_and_reader_queries_do_work_linear_in_the_samples():
    """N-b of the fourth review and N2 of the review at 9a111992: a flood of readings, approved
    above-limit rows entered newest first, and decision-grade rows dated ahead each cost one
    pass. Twice the rows may cost about twice the work; the query before did four times."""
    from api.canonical_well_capability import WQ_DECISION_GRADE_QUALITY_LIST, WQ_SOURCE_STATE_SQL
    from api.irrigation_source_binding import ACTIVE_BINDINGS_SQL

    def rows(n, now):
        def ev(recorded, by="m"):
            return {"recorded_by": by, "recorded_at": recorded.isoformat()}

        for i in range(n):
            ago = now - timedelta(minutes=2 * i + 90)
            yield ago, "measured", 5, ev(ago)
            yield ago, "certified", 5, ev(now - timedelta(hours=1) + timedelta(seconds=i))
            ahead = now + timedelta(milliseconds=100 * i + 10_000)
            yield ahead, "certified", 1, ev(now)

    async def case(client, admin, act, seed, read):
        work = {}
        for n in (150, 300):
            tenant = str(uuid.uuid4())
            source, field = await seed(tenant)
            now = datetime.now(UTC)
            await _insert_rows(admin, tenant, source, rows(n, now))
            conn = await asyncpg.connect(APP_URL)
            try:
                async with conn.transaction():
                    await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
                    for name, sql, key in (
                        ("reader", ACTIVE_BINDINGS_SQL, field),
                        ("writer", WQ_SOURCE_STATE_SQL, source),
                    ):
                        work[name, n] = await _query_work(
                            conn, sql, key, now, WQ_DECISION_GRADE_QUALITY_LIST
                        )
            finally:
                await conn.close()
        for name in ("reader", "writer"):
            assert work[name, 150] > 450, work  # the plan did read the samples
            assert work[name, 300] < 2.5 * work[name, 150], work

    _run(case)


def test_a_preventive_stop_is_neither_classified_nor_made_to_wait():
    """N3 and the owner's rule: an above-limit reading is written in the same two statements
    whatever the source holds, and at once while another session holds the source's lock."""

    async def case(client, admin, act, seed, read):
        from api.canonical_well_capability import WaterQualitySampleRequest, record_water_quality

        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        act(tenant)
        await _post(client, source, _certified(now - timedelta(days=1), "1.2"))
        holder, conn = await asyncpg.connect(APP_URL), await asyncpg.connect(APP_URL)
        statements = []
        try:
            held = holder.transaction()
            await held.start()
            await holder.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
            await record_water_quality(
                holder,
                WaterQualitySampleRequest(**_certified(now - timedelta(hours=5), "1")),
                tenant_id=tenant,
                source_id=source,
                actor_id=str(uuid.uuid4()),
                now=now,
            )
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
                conn.add_query_logger(lambda record: statements.append(record.query))
                await asyncio.wait_for(
                    record_water_quality(
                        conn,
                        WaterQualitySampleRequest(sampled_at=now, ec_ds_m="9"),
                        tenant_id=tenant,
                        source_id=source,
                        actor_id=str(uuid.uuid4()),
                        now=now,
                    ),
                    20,
                )
            [binding] = await read(tenant, field)
            assert _gate(binding)["blocking_reasons"] == ["WATER_QUALITY_UNVALIDATED_HAZARD"]
            await held.commit()
        finally:
            await holder.close()
            await conn.close()
        writes = [q for q in statements if q.lstrip().upper().startswith(("SELECT", "INSERT"))]
        assert len(writes) == 2 and "INSERT INTO" in writes[1], statements
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == ["WATER_QUALITY_UNVALIDATED_HAZARD"]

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
        # Two cleared stops written more than 24 hours ago do not count toward the window.
        for hours in (32, 28):
            old = now - timedelta(hours=hours)
            ev = {"recorded_by": recorder, "recorded_at": old.isoformat()}
            await _insert_rows(admin, tenant, source, [(old, "measured", Decimal("4.8"), ev)])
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
        # Flagged, the recorder's next reading still stops the served path at once; the recorder
        # is named to those who may approve samples, and others get the count only.
        act(tenant, role="manager", user_id=recorder)
        await _post(client, source, {"sampled_at": now.isoformat(), "ec_ds_m": "4.8"})
        for role, named in (("agronomist", True), ("owner", True), ("viewer", False)):
            act(tenant, role=role)
            body = (
                await client.post(f"/api/v1/fields/{field}/irrigation/mpc/recommendation", json={})
            ).json()
            assert body["reason"] == "water_salinity_gate_blocked", (role, body)
            [served] = body["source_verdicts"]
            assert served["blocking_reasons"] == ["WATER_QUALITY_UNVALIDATED_HAZARD"]
            assert served["stop_review_count"] == 1 and "stop_review_recorders" not in served
            assert body.get("stop_review_recorders") == ({source: [recorder]} if named else None)
            assert (recorder in json.dumps(body)) is named, role

    _run(case)


def test_the_stop_review_counts_by_write_time_order_and_a_named_recorder():
    """The monitor of the review at 9a111992: backdated readings count (the window is over the
    write time); a reading that nothing written after it cleared, or that a specialist's result
    confirmed, does not; and rows without a recorder name nobody."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        now = datetime.now(UTC)

        async def flagged(taken, by, *, clear_first=False, ec="1"):
            source, field = await seed(tenant)
            clearing = _certified(now - timedelta(minutes=1), ec)
            if clear_first:
                await _by_two(tenant, source, clearing)
            for i in range(3):
                at = taken - timedelta(minutes=i)
                if by is None:
                    ev = {"recorded_at": (now - timedelta(minutes=5)).isoformat()}
                    await _insert_rows(admin, tenant, source, [(at, "measured", 5, ev)])
                else:
                    act(tenant, role="manager", user_id=by)
                    await _post(client, source, {"sampled_at": at.isoformat(), "ec_ds_m": "5"})
            if not clear_first:
                await _by_two(tenant, source, clearing)
            [binding] = await read(tenant, field)
            assert binding["unvalidated_hazard_present"] is clear_first
            return binding["stop_review_recorders"]

        user = str(uuid.uuid4())
        assert await flagged(now - timedelta(hours=2), user) == [user]
        assert await flagged(now - timedelta(hours=25), user) == [user]
        assert await flagged(now - timedelta(hours=2), user, clear_first=True) == []
        assert await flagged(now - timedelta(hours=2), None) == []
        # A specialist's result that confirms the hazard is no sign of abuse.
        assert await flagged(now - timedelta(hours=2), user, ec="5") == []

    _run(case)


def test_a_caller_clock_running_behind_still_counts_the_block_it_would_read():
    """The reader runs on the application's clock too. A pending hazard at now-2min, cleared by
    two specialists at now-1min, still blocks a reader whose clock is 90 seconds behind, so one
    specialist's in-limit result classified on that clock is a lift."""

    async def case(client, admin, act, seed, read):
        from api.canonical_well_capability import WaterQualitySampleRequest, record_water_quality

        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        hazard = _certified(now - timedelta(minutes=2), "6")
        await _record(tenant, source, str(uuid.uuid4()), hazard)
        await _by_two(tenant, source, _certified(now - timedelta(minutes=1), "1"))
        behind = now - timedelta(seconds=90)
        [binding] = await read(tenant, field, at=behind)
        assert binding["pending_hazard_present"] is True
        conn = await asyncpg.connect(APP_URL)
        try:
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
                out = await record_water_quality(
                    conn,
                    WaterQualitySampleRequest(**_certified(behind, "1")),
                    tenant_id=tenant,
                    source_id=source,
                    actor_id=str(uuid.uuid4()),
                    now=behind,
                )
        finally:
            await conn.close()
        assert out["risk_reasons"] == ["lifts_salinity_block"]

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


# ── ADR-0052: a decision-grade result is a specialist's ──────────────────────────────────────────
def test_enforced_specialties_decide_who_certifies_approves_and_rejects(monkeypatch):
    monkeypatch.setenv("SAHOOL_SPECIALTY_ENFORCE", "1")

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, _field = await seed(tenant)

        async def grant(who, specialty, action="grant"):
            async with admin.transaction():
                for key, value in (
                    ("app.current_tenant", tenant),
                    ("app.current_user_id", "u-owner"),
                    ("app.current_role", "owner"),
                ):
                    await admin.execute("SELECT set_config($1, $2, true)", key, value)
                await admin.execute(
                    "INSERT INTO user_specialty_events (tenant_id, user_id, specialty, action,"
                    " actor_user_id, reason) VALUES ($1,$2,$3,$4,'u-owner','synthetic grant')",
                    uuid.UUID(tenant),
                    who,
                    specialty,
                    action,
                )

        now = datetime.now(UTC)
        first = act(tenant)
        await grant(first, "irrigation")
        refused = await _post(client, source, _certified(now - timedelta(days=2), "4.5"))
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"] == {
            "error": "specialty_required",
            "specialty": "water_quality",
        }
        # An ordinary observation is not a decision and needs no specialty.
        plain = {"sampled_at": (now - timedelta(days=3)).isoformat(), "ec_ds_m": "1"}
        assert (await _post(client, source, plain)).status_code == 201
        await grant(first, "water_quality")
        key = str(uuid.uuid4())
        decision = _certified(now - timedelta(days=1), "4.5")
        hazard = await _post(client, source, decision, key)
        await grant(first, "water_quality", "revoke")
        assert (await _post(client, source, decision, key)).status_code == 403
        await grant(first, "water_quality")
        assert (await _post(client, source, decision, key)).json()["sample_id"] == hazard.json()[
            "sample_id"
        ]
        assert hazard.status_code == 201 and hazard.json()["pending_second_approval"] is True

        second = act(tenant)
        approval = {"approves_sample_id": hazard.json()["sample_id"]}
        rejection = {"rejects_sample_id": hazard.json()["sample_id"], "reason": "synthetic reason"}
        for change in (None, "grant", "revoke"):  # never held, or no longer held
            if change:
                await grant(second, "water_quality", change)
            if change != "grant":
                for body in (approval, rejection):
                    no = await _post(client, source, body)
                    assert no.status_code == 403, (body, no.text)
                    assert no.json()["detail"]["error"] == "specialty_required"
        assert await _decision_grade_count(admin, source) == 0
        await grant(second, "water_quality")
        assert (await _post(client, source, approval)).status_code == 201
        assert await _decision_grade_count(admin, source) == 1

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


# ── Review of #2003 at 9a111992: rejected corrections, id spellings, the shared state query ──


async def _record(tenant, source, actor, body):
    """The writer on its own connection and transaction, as the route runs it."""
    from api.canonical_well_capability import WaterQualitySampleRequest, record_water_quality

    conn = await asyncpg.connect(APP_URL)
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
            return await record_water_quality(
                conn,
                WaterQualitySampleRequest(**body),
                tenant_id=tenant,
                source_id=source,
                actor_id=actor,
                now=datetime.now(UTC),
            )
    finally:
        await conn.close()


async def _by_two(tenant, source, body):
    """A result that takes effect: a second specialist approves it if it waits for one."""
    out = await _record(tenant, source, str(uuid.uuid4()), body)
    if out["pending_second_approval"]:
        approval = {"approves_sample_id": out["sample_id"]}
        out = await _record(tenant, source, str(uuid.uuid4()), approval)
    assert out["decision_grade"] is True, out
    return out["sample_id"]


async def _reject_by_two(tenant, source, sample_id):
    reject = {"rejects_sample_id": sample_id, "reason": "not this well"}
    for _ in range(2):
        out = await _record(tenant, source, str(uuid.uuid4()), reject)
    assert out["rejection_confirmed"] is True, out


async def _refusal(tenant, source, actor, body):
    from api.canonical_well_capability import WaterQualityRefused

    with pytest.raises(WaterQualityRefused) as refused:
        await _record(tenant, source, actor, body)
    return refused.value.status, refused.value.error


LATE = ["WATER_QUALITY_LATE_RESULT_UNRECONCILED"]


def test_rejecting_a_correction_makes_the_corrected_result_count_again():
    """B1: O (approved, EC 5.5, late) blocks; two specialists correct it to 4.0; two reject only
    the correction. Nobody rejected O, so it blocks again, one specialist cannot clear it, and
    it can be corrected again. Every row stays as it was recorded."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        at = now - timedelta(days=3)
        await _by_two(tenant, source, _certified(now - timedelta(days=1), "1.2"))
        original = await _by_two(tenant, source, _certified(at, "5.5"))
        correct = {"corrects_sample_id": original}
        correction = await _by_two(tenant, source, _certified(at, "4.0", **correct))
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == LATE
        kept = "SELECT jsonb_agg(to_jsonb(q) ORDER BY id) FROM irrigation_water_quality_samples q"
        kept += " WHERE id = ANY($1::uuid[])"
        before = await admin.fetchval(kept, [original, correction])
        await _reject_by_two(tenant, source, correction)
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == LATE
        assert await admin.fetchval(kept, [original, correction]) == before
        one = await _record(tenant, source, str(uuid.uuid4()), _certified(now, "1.0"))
        assert one["risk_reasons"] == ["lifts_salinity_block"]
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "blocked"
        # Corrected again, within the limit: two specialists decide, and only then it clears.
        again = await _by_two(tenant, source, _certified(at, "1.1", **correct))
        assert again != correction
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "clear"

    _run(case)


@pytest.mark.parametrize("rejected", ["last", "middle", "both"])
def test_a_chain_of_corrections_falls_back_to_the_last_result_nobody_rejected(rejected):
    """B1 on a chain: O (5.5) corrected by C1 (4.5), corrected by C2. Rejecting C2 brings C1
    back and leaves O corrected; rejecting C1 (or both) brings O back. What was written while O
    was corrected away, even C2 and a later in-limit result, does not clear it."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        at = now - timedelta(days=3)
        await _by_two(tenant, source, _certified(now - timedelta(days=1), "1.2"))
        original = await _by_two(tenant, source, _certified(at, "5.5"))
        first = await _by_two(tenant, source, _certified(at, "4.5", corrects_sample_id=original))
        # Only an above-limit result can be rejected, so C2 is in limit where C1 is.
        ec = "1.0" if rejected == "middle" else "4.0"
        second = await _by_two(tenant, source, _certified(at, ec, corrects_sample_id=first))
        if rejected == "middle":
            [binding] = await read(tenant, field)
            assert _gate(binding)["status"] == "clear"
            later = _certified(now - timedelta(hours=2), "1.1")
            assert (await _record(tenant, source, str(uuid.uuid4()), later))["risk_reasons"] == []
        if rejected != "middle":
            await _reject_by_two(tenant, source, second)
        if rejected != "last":
            await _reject_by_two(tenant, source, first)
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == LATE
        one = await _record(tenant, source, str(uuid.uuid4()), _certified(now, "1.0"))
        assert one["risk_reasons"] == ["lifts_salinity_block"]
        counts, replaced = (first, original) if rejected == "last" else (original, None)
        if replaced is not None:
            body = _certified(at, "1", corrects_sample_id=replaced)
            assert await _refusal(tenant, source, str(uuid.uuid4()), body) == (
                409,
                "water_quality_sample_already_corrected",
            )
        await _by_two(tenant, source, _certified(at, "1", corrects_sample_id=counts))
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "clear"

    _run(case)


def test_every_spelling_of_the_source_id_takes_the_same_lock():
    """B2: while one session holds an uncommitted approval of an above-limit result, an in-limit
    result sent under any spelling of the same source waits and needs two specialists."""
    from urllib.parse import quote

    async def case(client, admin, act, seed, read):
        from api.canonical_well_capability import WaterQualitySampleRequest, record_water_quality

        tenant = str(uuid.uuid4())
        source, _ = await seed(tenant)
        now = datetime.now(UTC)
        act(tenant)
        await _post(client, source, _certified(now - timedelta(days=1), "1.5"))
        above = _certified(now - timedelta(minutes=2), "8")
        above = await _record(tenant, source, str(uuid.uuid4()), above)
        holder = await asyncpg.connect(APP_URL)
        try:
            held = holder.transaction()
            await held.start()
            await holder.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
            await record_water_quality(
                holder,
                WaterQualitySampleRequest(approves_sample_id=above["sample_id"]),
                tenant_id=tenant,
                source_id=source,
                actor_id=str(uuid.uuid4()),
                now=now,
            )
            spellings = [
                source,
                source.upper(),
                f"{{{source}}}",
                f"urn:uuid:{source}",
                source.replace("-", ""),
            ]
            # One at a time, so each has a pool connection and waits for the lock alone.
            in_limit = _certified(now - timedelta(minutes=1), "1.0")
            for spelling in spellings[1:]:
                task = asyncio.create_task(_post(client, quote(spelling, safe=""), in_limit))
                await asyncio.sleep(0.3)
                waited = not task.done()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                assert waited, f"{spelling} did not wait for the source lock"
            await held.commit()
        finally:
            await holder.close()
        key = str(uuid.uuid4())
        answers = [
            (await _post(client, quote(spelling, safe=""), in_limit, key)).json()
            for spelling in spellings
        ]
        assert answers[0]["risk_reasons"] == ["lifts_salinity_block"]
        # The same key and body on the same source is one request, however the id is spelled.
        assert {a["sample_id"] for a in answers} == {answers[0]["sample_id"]}

    _run(case)


def test_a_specialist_needs_an_identity_and_one_person_is_one_in_any_spelling():
    async def case(client, admin, act, seed, read):
        tenant, person = str(uuid.uuid4()), str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        await _by_two(tenant, source, _certified(now - timedelta(days=1), "1.2"))
        pending = await _record(tenant, source, person, _certified(now - timedelta(days=3), "5.5"))
        approve = {"approves_sample_id": pending["sample_id"]}
        reject = {"rejects_sample_id": pending["sample_id"], "reason": "wrong vial"}
        nobody = (403, "water_quality_specialist_identity_required")
        for blank in ("", "  "):
            for body in (approve, reject):
                assert await _refusal(tenant, source, blank, body) == nobody
        assert await _refusal(tenant, source, person.upper(), approve) == (
            403,
            "water_quality_second_approver_must_differ",
        )
        await _record(tenant, source, person, reject)
        assert await _refusal(tenant, source, "", reject) == nobody
        assert await _refusal(tenant, source, person.upper(), reject) == (
            403,
            "water_quality_second_rejecter_must_differ",
        )
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == ["WATER_QUALITY_HAZARD_PENDING_APPROVAL"]
        # On another source: nobody's in-limit result does not become decision-grade, and the
        # preventive stop is never refused, certified or not.
        for body, flag in (
            ({"sampled_at": now, "ec_ds_m": "9"}, "unvalidated_hazard_present"),
            (_certified(now, "9"), "pending_hazard_present"),
        ):
            other, field = await seed(tenant)
            assert await _refusal(tenant, other, " ", _certified(now, "1")) == nobody
            await _record(tenant, other, "", body)
            [binding] = await read(tenant, field)
            assert binding[flag] is True

    _run(case)


def test_approving_again_a_result_whose_approval_was_rejected_is_a_conflict():
    """N5: the approval of a pending result was rejected by two. Approving the pending one again
    is refused, not answered "already approved"."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        lab, late = await _make_late(client, act, tenant, source, datetime.now(UTC))
        await _reject_by_two(tenant, source, late["sample_id"])
        act(tenant)
        resp = await _post(client, source, {"approves_sample_id": lab["sample_id"]})
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"] == {"error": "water_quality_sample_rejected"}
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "clear"

    _run(case)


def test_a_nul_character_in_a_text_is_422_and_writes_nothing():
    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, _ = await seed(tenant)
        _, late = await _make_late(client, act, tenant, source, datetime.now(UTC))
        count = "SELECT count(*) FROM irrigation_water_quality_samples WHERE water_source_id = $1"
        before = await admin.fetchval(count, uuid.UUID(source))
        taken = datetime.now(UTC)
        for body in (
            {"rejects_sample_id": late["sample_id"], "reason": "a\x00b"},
            _certified(taken, "1", laboratory="L\x00"),
            _certified(taken, "1", report_ref="\x00"),
        ):
            resp = await _post(client, source, body)
            assert resp.status_code == 422, resp.text
            assert resp.json()["detail"] == {"error": "water_quality_text_has_nul"}
        assert await admin.fetchval(count, uuid.UUID(source)) == before

    _run(case)


def test_newer_evidence_does_not_hide_an_above_limit_reading_written_after_it():
    """Write order for readings: a reading taken before the latest evidence but written after it
    still stops the source; the evidence written before never cleared it."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        await _by_two(tenant, source, _certified(now - timedelta(hours=1), "1"))
        reading = {"sampled_at": now - timedelta(hours=2), "ec_ds_m": "9"}
        await _record(tenant, source, str(uuid.uuid4()), reading)
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == ["WATER_QUALITY_UNVALIDATED_HAZARD"]

    _run(case)


def test_a_rejected_result_clears_nothing_and_is_never_the_latest_evidence():
    """A rejected result is no evidence: the reading and the pending result it had cleared stop
    the source again, and with the newer evidence corrected away it is not the latest."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        await _by_two(tenant, source, _certified(now - timedelta(hours=1), "1.2"))
        reading = {"sampled_at": now - timedelta(days=4), "ec_ds_m": "7"}
        await _record(tenant, source, str(uuid.uuid4()), reading)
        waiting = _certified(now - timedelta(days=5), "6")
        await _record(tenant, source, str(uuid.uuid4()), waiting)
        both = ["WATER_QUALITY_HAZARD_PENDING_APPROVAL", "WATER_QUALITY_UNVALIDATED_HAZARD"]
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == both
        late = await _by_two(tenant, source, _certified(now - timedelta(days=3), "5"))
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == LATE
        await _reject_by_two(tenant, source, late)
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == both
        # Only the rejected result carries EC once the EC of the newer one is withdrawn (a row
        # the writer now refuses, F3).
        source, field = await seed(tenant)
        at = now - timedelta(hours=1)
        newer = await _by_two(tenant, source, _certified(at, "1.2"))
        late = await _by_two(tenant, source, _certified(now - timedelta(days=3), "5"))
        await _reject_by_two(tenant, source, late)
        ev = {"recorded_by": "s", "corrects_sample_id": newer, "approves_sample_id": "p"}
        await _insert_rows(admin, tenant, source, [(at, "certified", None, ev)])
        [binding] = await read(tenant, field)
        assert binding["water_quality_sample_id"] not in (newer, late)
        assert _gate(binding)["blocking_reasons"] == ["WATER_QUALITY_EC_REQUIRED"]
        fresh = await _record(tenant, source, str(uuid.uuid4()), _certified(now, "1"))
        assert fresh["risk_reasons"] == [] and fresh["decision_grade"] is True

    _run(case)


def test_an_approved_result_dated_ahead_of_the_latest_evidence_is_not_late():
    """An approved hazard dated within the clock skew is the coming validated block, not a late
    result: it cannot be rejected."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        await _by_two(tenant, source, _certified(now - timedelta(days=1), "1.2"))
        ahead = await _by_two(tenant, source, _certified(now + timedelta(minutes=4), "6"))
        body = {"rejects_sample_id": ahead, "reason": "not late"}
        assert await _refusal(tenant, source, str(uuid.uuid4()), body) == (
            409,
            "water_quality_rejection_target_not_late",
        )
        at = now + timedelta(minutes=5)
        [binding] = await read(tenant, field, at=at)
        assert _gate(binding, at=at)["blocking_reasons"] == ["WATER_SALINITY_LIMIT_EXCEEDED"]

    _run(case)


# ── Review of #2003 at 402994ad: leftover approvals, stops dated ahead, missing EC ───────────

PENDING = ["WATER_QUALITY_HAZARD_PENDING_APPROVAL"]
UNVALIDATED = ["WATER_QUALITY_UNVALIDATED_HAZARD"]
OUTDATED = {"error": "water_quality_certified_before_newer_hazard"}


@pytest.mark.parametrize("hazard", ["late", "pending", "mixed"])
def test_a_leftover_approval_never_clears_a_hazard_written_after_its_first_certification(hazard):
    """F1: A certified an in-limit lift twice (a double post) and B approved one. A hazard
    written since is not cleared by B alone approving the other: the answer is 409, and a new
    result certified and approved after the hazard clears it."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        c, d = str(uuid.uuid4()), str(uuid.uuid4())

        async def send(user, body):
            act(tenant, user_id=user)
            return await _post(client, source, body)

        block = (await send(c, _certified(now - timedelta(days=4), "5"))).json()
        await send(d, {"approves_sample_id": block["sample_id"]})
        a, b = str(uuid.uuid4()), str(uuid.uuid4())
        lift = _certified(now - timedelta(hours=1), "1")
        p1, p2 = [(await send(a, lift)).json()["sample_id"] for _ in range(2)]
        assert (await send(b, {"approves_sample_id": p1})).status_code == 201
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "clear"
        if hazard == "late":
            routine = (await send(None, _certified(now - timedelta(hours=2), "1.5"))).json()
            assert routine["decision_grade"] is True
            late = (await send(c, _certified(now - timedelta(days=2), "8"))).json()
            await send(d, {"approves_sample_id": late["sample_id"]})
            reasons = LATE
        else:
            await send(c, _certified(now - timedelta(hours=3), "9"))
            reasons = PENDING
        if hazard == "mixed":
            reading = {"sampled_at": (now - timedelta(hours=3)).isoformat(), "ec_ds_m": "7"}
            await send(d, reading)
            reasons = PENDING + UNVALIDATED
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == reasons
        refused = await send(b, {"approves_sample_id": p2})
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == reasons, refused.text
        assert refused.status_code == 409 and refused.json()["detail"] == OUTDATED
        # The first approval, repeated, still answers with its own row.
        assert (await send(b, {"approves_sample_id": p1})).json()["already_approved"] is True
        again = (await send(a, lift)).json()
        assert again["risk_reasons"] == ["lifts_salinity_block"]
        assert (await send(b, {"approves_sample_id": again["sample_id"]})).status_code == 201
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "clear"

    _run(case)


def test_an_approval_already_stored_clears_only_what_was_written_before_its_first_act():
    """F1 in the reader: a row the previous writer let through (certified before the hazard,
    approved after it) does not clear the hazard."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        now = datetime.now(UTC)
        for kind, reasons in (("certified", LATE), ("pending", PENDING), ("reading", UNVALIDATED)):
            source, field = await seed(tenant)
            taken, first = now - timedelta(hours=1), now - timedelta(minutes=30)
            pending_id = str(uuid.uuid4())
            ev = {"recorded_by": "a", "recorded_at": first.isoformat()}
            await admin.execute(
                "INSERT INTO irrigation_water_quality_samples"
                " (id, tenant_id, water_source_id, sampled_at, quality, ec_ds_m, evidence)"
                " VALUES ($1::uuid, $2::uuid, $3::uuid, $4, 'measured', 1, $5::jsonb)",
                *(pending_id, tenant, source, taken),
                json.dumps({**ev, "pending_second_approval": True}),
            )
            hazard = {**ev, "recorded_at": (first + timedelta(minutes=5)).isoformat()}
            if kind == "pending":
                hazard["pending_second_approval"] = True
            quality = "certified" if kind == "certified" else "measured"
            second = {**ev, "recorded_at": (first + timedelta(minutes=9)).isoformat()}
            second["approves_sample_id"] = pending_id
            before = taken - timedelta(hours=1)
            rows = [(before, quality, 8, hazard), (taken, "certified", 1, second)]
            await _insert_rows(admin, tenant, source, rows)
            [binding] = await read(tenant, field)
            assert _gate(binding)["blocking_reasons"] == reasons, kind

    _run(case)


def test_a_leftover_correction_or_rejection_does_not_undo_what_two_people_decided_since():
    """The same shape: C1 and C2 both correct O (EC 5). C1 is approved, then rejected by two, so
    O stands again; B alone approving C2 is 409. And a first rejection of O from before that
    does not count toward a rejection after it."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        await _by_two(tenant, source, _certified(now - timedelta(days=1), "1.2"))
        at = now - timedelta(days=3)
        old = await _by_two(tenant, source, _certified(at, "5"))
        x, y, z = (str(uuid.uuid4()) for _ in range(3))
        reject = {"rejects_sample_id": old, "reason": "wrong vial"}
        await _record(tenant, source, x, reject)
        lower = _certified(at, "1", corrects_sample_id=old)
        c2 = await _record(tenant, source, str(uuid.uuid4()), lower)
        c1 = await _by_two(tenant, source, _certified(at, "4", corrects_sample_id=old))
        approve = {"approves_sample_id": c2["sample_id"]}
        assert await _refusal(tenant, source, y, approve) == (
            409,
            "water_quality_sample_already_corrected",
        )
        await _reject_by_two(tenant, source, c1)
        assert await _refusal(tenant, source, y, approve) == (409, OUTDATED["error"])
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == LATE
        out = await _record(tenant, source, y, reject)
        assert out["rejection_confirmed"] is False and out["first_rejecter"] == y
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == LATE
        out = await _record(tenant, source, z, reject)
        assert (out["first_rejecter"], out["second_rejecter"]) == (y, z)
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "clear"
        # The same when the sample put back in force is within the limit and blocks nothing.
        at = now - timedelta(days=2)
        old = await _by_two(tenant, source, _certified(at, "1.5"))
        lower = _certified(at, "1.1", corrects_sample_id=old)
        c2 = await _record(tenant, source, x, lower)
        c1 = await _by_two(tenant, source, _certified(at, "4", corrects_sample_id=old))
        await _reject_by_two(tenant, source, c1)
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "clear"
        approve = {"approves_sample_id": c2["sample_id"]}
        assert await _refusal(tenant, source, y, approve) == (409, OUTDATED["error"])

    _run(case)


@pytest.mark.parametrize("kind", ["reading", "certified", "approved"])
def test_a_stop_dated_ahead_or_read_by_a_slow_clock_blocks_when_it_is_written(kind):
    """F2: a hazard dated up to 5 minutes ahead blocks now, one written now blocks a reader
    whose clock is a minute behind, and one specialist's in-limit result is a lift."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        for ahead, behind in ((4, 0), (0, 1)):
            source, field = await seed(tenant)
            now = datetime.now(UTC)
            act(tenant)
            await _post(client, source, _certified(now - timedelta(days=1), "1.2"))
            taken = now + timedelta(minutes=ahead)
            if kind == "reading":
                hazard = {"sampled_at": taken.isoformat(), "ec_ds_m": "9"}
            else:
                hazard = _certified(taken, "9")
            act(tenant)
            sent = await _post(client, source, hazard)
            assert sent.status_code == 201, sent.text
            if kind == "approved":
                act(tenant)
                await _post(client, source, {"approves_sample_id": sent.json()["sample_id"]})
            reasons = {"reading": UNVALIDATED, "certified": PENDING, "approved": LATE}[kind]
            at = now - timedelta(minutes=behind)
            [binding] = await read(tenant, field, at=at)
            assert _gate(binding, at=at)["blocking_reasons"] == reasons, (ahead, behind)
            act(tenant)
            routine = (await _post(client, source, _certified(now, "1"))).json()
            lifts = [] if kind == "reading" else ["lifts_salinity_block"]
            assert routine["risk_reasons"] == lifts

    _run(case)


def test_in_limit_evidence_dated_ahead_clears_nothing_before_its_time():
    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        act(tenant)
        await _post(client, source, _certified(now - timedelta(days=1), "1.2"))
        await _post(client, source, {"sampled_at": now.isoformat(), "ec_ds_m": "9"})
        ahead = now + timedelta(minutes=4)
        out = (await _post(client, source, _certified(ahead, "1"))).json()
        assert out["decision_grade"] is True
        for at, reasons in ((now, UNVALIDATED), (ahead, [])):
            [binding] = await read(tenant, field, at=at)
            assert _gate(binding, at=at)["blocking_reasons"] == reasons

    _run(case)


def test_a_correction_cannot_remove_the_ec_of_a_sample():
    """F3: a pH-only correction of a late EC 5 took the gate to clear. It is refused, and where
    such a row exists the EC keeps blocking until it is corrected with an EC."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        now = datetime.now(UTC)
        at = now - timedelta(days=3)
        source, field = await seed(tenant)
        newer = await _by_two(tenant, source, _certified(now - timedelta(days=1), "1.2"))
        old = await _by_two(tenant, source, _certified(at, "5"))
        for target, taken in ((old, at), (newer, now - timedelta(days=1))):
            body = _certified(taken, "1", ph="7", corrects_sample_id=target) | {"ec_ds_m": None}
            assert await _refusal(tenant, source, str(uuid.uuid4()), body) == (
                422,
                "water_quality_correction_needs_ec",
            )
        # A pending one from before is refused at its approval.
        waiting = {
            "recorded_by": "s1",
            "first_approver": "s1",
            "pending_second_approval": True,
            "proposed_quality": "certified",
            "corrects_sample_id": old,
        }
        await _insert_rows(admin, tenant, source, [(at, "measured", None, waiting)])
        pending_id = await admin.fetchval(
            "SELECT id FROM irrigation_water_quality_samples"
            " WHERE water_source_id = $1 AND ec_ds_m IS NULL",
            uuid.UUID(source),
        )
        approve = {"approves_sample_id": str(pending_id)}
        assert await _refusal(tenant, source, "s2", approve) == (
            422,
            "water_quality_correction_needs_ec",
        )
        # One approved before: the EC still blocks, and can be corrected properly.
        done = {"recorded_by": "s2", "corrects_sample_id": old}
        done["approves_sample_id"] = str(pending_id)
        await _insert_rows(admin, tenant, source, [(at, "certified", None, done)])
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == LATE
        await _by_two(tenant, source, _certified(at, "1.9", corrects_sample_id=old))
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "clear"
        # An in-limit EC withdrawn that way no longer validates the reading it had cleared.
        source, field = await seed(tenant)
        reading = {"sampled_at": now - timedelta(days=4), "ec_ds_m": "7"}
        await _record(tenant, source, str(uuid.uuid4()), reading)
        cleared = await _by_two(tenant, source, _certified(at, "1"))
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "clear"
        done["corrects_sample_id"] = cleared
        await _insert_rows(admin, tenant, source, [(at, "certified", None, done)])
        [binding] = await read(tenant, field)
        assert binding["unvalidated_hazard_present"] is True

    _run(case)


def test_evidence_stamped_by_a_clock_that_ran_ahead_does_not_clear_a_later_hazard():
    """The clock was an hour ahead when in-limit evidence was written, then was set back: a
    stop written since is stamped after it, and so is the evidence that clears the stop."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        for certified in (False, True):
            source, field = await seed(tenant)
            now = datetime.now(UTC)
            fast = {"recorded_by": "s", "recorded_at": (now + timedelta(hours=1)).isoformat()}
            fast["approves_sample_id"] = "p"
            row = (now - timedelta(hours=1), "certified", 1, fast)
            await _insert_rows(admin, tenant, source, [row])
            taken = now - timedelta(hours=2)
            stop = _certified(taken, "9") if certified else {"sampled_at": taken, "ec_ds_m": "9"}
            await _record(tenant, source, str(uuid.uuid4()), stop)
            [binding] = await read(tenant, field)
            assert _gate(binding)["blocking_reasons"] == (PENDING if certified else UNVALIDATED)
            await _by_two(tenant, source, _certified(now, "1.1"))
            [binding] = await read(tenant, field)
            assert _gate(binding)["status"] == "clear"

    _run(case)


def test_a_certified_stop_waits_for_no_lock_and_one_person_never_clears_it():
    """A certified above-limit result is stored while another session holds the source lock, and
    blocks at once. An in-limit result classified by one specialist before that stop was
    committed, and written after it, does not clear it."""

    async def case(client, admin, act, seed, read):
        from api.canonical_well_capability import WaterQualitySampleRequest, record_water_quality

        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        await _by_two(tenant, source, _certified(now - timedelta(days=1), "1.2"))
        stopper, holder = await asyncpg.connect(APP_URL), await asyncpg.connect(APP_URL)

        async def write(conn, body):
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
            return await record_water_quality(
                conn,
                WaterQualitySampleRequest(**body),
                tenant_id=tenant,
                source_id=source,
                actor_id=str(uuid.uuid4()),
                now=datetime.now(UTC),
            )

        try:
            stopping, holding = stopper.transaction(), holder.transaction()
            await stopping.start()
            await holding.start()
            stop = await write(stopper, _certified(now - timedelta(hours=2), "9"))
            in_limit = write(holder, _certified(now - timedelta(hours=1), "1"))
            unseen = await asyncio.wait_for(in_limit, 20)
            assert unseen["decision_grade"] is True and stop["pending_second_approval"] is True
            # The holder has the lock and idles; a second stop does not wait for it.
            second = _record(tenant, source, str(uuid.uuid4()), _certified(now, "8"))
            assert (await asyncio.wait_for(second, 20))["pending_second_approval"] is True
            [binding] = await read(tenant, field)
            assert _gate(binding)["blocking_reasons"] == PENDING
            await stopping.commit()
            await holding.commit()
        finally:
            await stopper.close()
            await holder.close()
        newer = _certified(now + timedelta(minutes=1), "1")
        lift = await _record(tenant, source, str(uuid.uuid4()), newer)
        assert lift["risk_reasons"] == ["lifts_salinity_block"]
        await admin.execute(
            "DELETE FROM irrigation_water_quality_samples WHERE water_source_id = $1"
            " AND ec_ds_m = 8",
            uuid.UUID(source),
        )
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == PENDING

    _run(case)


def test_a_result_exactly_at_the_limit_is_no_stop_and_still_a_lift():
    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        at_limit = _certified(now - timedelta(days=2), "3")
        routine = await _record(tenant, source, str(uuid.uuid4()), at_limit)
        assert routine["decision_grade"] is True and routine["risk_reasons"] == []
        await _by_two(tenant, source, _certified(now - timedelta(days=1), "3.000001"))
        lift = await _record(tenant, source, str(uuid.uuid4()), _certified(now, "3"))
        assert lift["risk_reasons"] == ["lifts_salinity_block"]
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "blocked"

    _run(case)


def test_an_above_limit_correction_that_cannot_apply_is_stored_as_a_stop():
    """The hazard is kept and the sender is told: a correction of a sample already corrected,
    of an unknown sample or with another time is stored on its own; so is one whose target was
    corrected before its approval."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        now = datetime.now(UTC)
        at = now - timedelta(days=1)
        source, field = await seed(tenant)
        target = await _by_two(tenant, source, _certified(at, "1.5"))
        act(tenant)
        waiting = await _post(client, source, _certified(at, "7", corrects_sample_id=target))
        assert "correction_not_applied" not in waiting.json()
        await _by_two(tenant, source, _certified(at, "1.4", corrects_sample_id=target))
        corrected = "water_quality_sample_already_corrected"
        for ec, names, taken, why in (
            ("9", target, at, corrected),
            ("8", str(uuid.uuid4()), at, "water_quality_correction_target_not_found"),
            ("6", target, at - timedelta(hours=1), corrected),
        ):
            act(tenant)
            sent = await _post(client, source, _certified(taken, ec, corrects_sample_id=names))
            assert sent.status_code == 201, sent.text
            assert sent.json()["correction_not_applied"] == why
            assert sent.json()["pending_second_approval"] is True
            assert sent.json()["risk_reasons"] == ["result_outside_approved_limits"]
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == PENDING
        act(tenant)
        approval = {"approves_sample_id": waiting.json()["sample_id"]}
        done = await _post(client, source, approval)
        assert done.status_code == 201 and done.json()["correction_not_applied"] == corrected
        [binding] = await read(tenant, field)
        assert binding["water_quality"]["ec_ds_m"] == 7.0
        stored = await admin.fetchval(
            "SELECT count(*) FROM irrigation_water_quality_samples WHERE water_source_id = $1"
            " AND evidence->>'corrects_sample_id' IS NOT NULL AND quality = 'certified'",
            uuid.UUID(source),
        )
        assert stored == 1

    _run(case)


# The shared state query against the rules read one row at a time (docs/adr/ADR-0045, items 6 to
# 20), on random histories shaped as the writer shapes them, corrections and rejections of
# corrections included.


def _history(rnd, now, size):
    rows, stamp = [], now - timedelta(hours=20)

    def add(sampled, quality, ec, **ev):
        ev = {"recorded_by": rnd.choice(["m1", "m2"]), "recorded_at": stamp.isoformat(), **ev}
        row = {"id": str(uuid.uuid4()), "sampled": sampled, "quality": quality, "ec": ec}
        rows.append({**row, "recorded": stamp, "ev": ev})

    for _ in range(size):
        stamp += timedelta(seconds=rnd.choice([0, 1, 60, 1800]))
        sampled = now + timedelta(minutes=rnd.choice([-600, -300, -60, -30, 0, 1, 3, 5]))
        ec = rnd.choice([None, 1, 2, 3, 4, 5, 6])
        approved = [r for r in rows if r["quality"] == "certified"]
        waiting = [r for r in rows if r["ev"].get("pending_second_approval")]
        kind = rnd.choice(
            ["reading", "certified", "waiting", "approve", "approve", "correct", "correct"]
            + ["reject", "reject"]
        )
        if kind == "reading":
            add(sampled, rnd.choice(["measured", "estimated"]), ec)
        elif kind == "certified":
            add(sampled, "certified", ec)
        elif kind == "waiting" and approved and rnd.random() < 0.3:
            target = rnd.choice(approved)
            names = {"corrects_sample_id": target["id"], "pending_second_approval": True}
            add(target["sampled"], "measured", ec, **names)
        elif kind == "waiting":
            add(sampled, "measured", ec, pending_second_approval=True)
        elif kind == "approve" and waiting:
            target = rnd.choice(waiting)
            names = {k: v for k, v in target["ev"].items() if k == "corrects_sample_id"}
            names["approves_sample_id"] = target["id"]
            add(target["sampled"], "certified", target["ec"], **names)
        elif kind == "correct" and approved:
            target = rnd.choice(approved)
            add(target["sampled"], "certified", ec, corrects_sample_id=target["id"])
        elif kind == "reject" and approved + waiting:
            target = rnd.choice(approved + waiting)
            second = {"second_rejecter": "b"} if rnd.random() < 0.8 else {}
            add(target["sampled"], "estimated", None, rejects_sample_id=target["id"], **second)
    return rows


def _rules(rows, at, limit):
    rejected = {}
    for r in rows:
        if r["ev"].get("second_rejecter"):
            target = r["ev"]["rejects_sample_id"]
            rejected[target] = max(rejected.get(target, r["recorded"]), r["recorded"])
    approved = {r["ev"].get("approves_sample_id") for r in rows}
    corrections = [
        r for r in rows if "corrects_sample_id" in r["ev"] and r["quality"] == "certified"
    ]
    written = {r["id"]: r["recorded"] for r in rows}

    def corrections_of(r):
        return [c for c in corrections if c["ev"]["corrects_sample_id"] == r["id"]]

    def live(r):
        return [c for c in corrections_of(r) if c["id"] not in rejected]

    def corrected(r):  # one without EC does not replace a sample with EC
        return any(c["ec"] is not None or r["ec"] is None for c in live(r))

    def clears(e):  # two people's result clears what was written before both acts
        return min(e["recorded"], written.get(e["ev"].get("approves_sample_id"), e["recorded"]))

    def since(r):  # when it was written, or last came back into force
        dropped = [rejected[c["id"]] for c in corrections_of(r) if c["id"] in rejected]
        return max([r["recorded"], *dropped])

    def above(r):
        return limit is not None and r["ec"] is not None and r["ec"] > limit

    seen = [r for r in rows if r["sampled"] <= at or above(r)]  # a stop waits for no clock
    counting = [
        r
        for r in seen
        if r["quality"] == "certified" and r["id"] not in rejected and not corrected(r)
    ]
    evidence = [r for r in counting if r["ec"] is not None and (above(r) or not live(r))]

    def newest(candidates):
        order = sorted(candidates, key=lambda r: r["id"])
        order.sort(key=lambda r: 99 if r["ec"] is None else r["ec"], reverse=True)
        return next(iter(sorted(order, key=lambda r: r["sampled"], reverse=True)), None)

    latest = newest([r for r in counting if r["sampled"] <= at])
    latest_ec = newest(evidence)
    waiting = [
        p
        for p in seen
        if p["ev"].get("pending_second_approval") and above(p)
        if p["id"] not in rejected and p["id"] not in approved
    ]
    readings = [
        u
        for u in seen
        if u["quality"] != "certified" and above(u) and not u["ev"].get("pending_second_approval")
    ]
    cleared = [
        u["ev"]["recorded_by"]
        for u in readings
        if any(
            not above(e) and e["sampled"] >= u["sampled"] and clears(e) > u["recorded"]
            for e in evidence
        )
    ]
    pending = [
        p
        for p in waiting
        if not any(
            "approves_sample_id" in e["ev"]
            and e["sampled"] > p["sampled"]
            and clears(e) > p["recorded"]
            for e in evidence
        )
    ]
    unvalidated = [
        u
        for u in readings
        if not any(e["sampled"] >= u["sampled"] and clears(e) > u["recorded"] for e in evidence)
    ]
    validated = [latest_ec] if latest_ec is not None and above(latest_ec) else []
    late = [
        h
        for h in evidence
        if h is not latest_ec and above(h) and not any(clears(e) > since(h) for e in evidence)
    ]
    blocking = pending + unvalidated + validated + late
    return {
        "sample": latest and latest["id"],
        "validated": bool(validated),
        "pending": bool(pending),
        "unvalidated": bool(unvalidated),
        "late": bool(late) or any(h is not latest for h in validated),
        "review": sorted(b for b in set(cleared) if cleared.count(b) >= 3),
        "newest": max((since(h) for h in blocking), default=None),
    }


@pytest.mark.parametrize("run", range(4))
def test_the_state_query_matches_the_rules_on_random_histories(run):
    async def case(client, admin, act, seed, read):
        from api.canonical_well_capability import (
            WQ_DECISION_GRADE_QUALITY_LIST,
            WQ_SOURCE_STATE_SQL,
        )

        rnd = random.Random(run)
        tenant = str(uuid.uuid4())
        conn = await asyncpg.connect(APP_URL)
        try:
            await conn.execute("SELECT set_config('app.current_tenant', $1, false)", tenant)
            for number in range(40):
                source, field = await seed(tenant)
                now = datetime.now(UTC)
                rows = _history(rnd, now, rnd.randint(1, 24))
                await admin.executemany(
                    "INSERT INTO irrigation_water_quality_samples (id, tenant_id,"
                    " water_source_id, sampled_at, quality, ec_ds_m, evidence)"
                    " VALUES ($1::uuid, $2::uuid, $3::uuid, $4, $5, $6, $7::jsonb)",
                    [
                        (r["id"], tenant, source, r["sampled"], r["quality"], r["ec"])
                        + (json.dumps(r["ev"]),)
                        for r in rows
                    ],
                )
                for minutes in (-120, 0, 2, 6):
                    at = now + timedelta(minutes=minutes)
                    expected = _rules(rows, at, 3)
                    [b] = await read(tenant, field, at=at)
                    got = {
                        "sample": b["water_quality_sample_id"],
                        "validated": expected["validated"],  # the reader does not name it
                        "pending": b["pending_hazard_present"],
                        "unvalidated": b["unvalidated_hazard_present"],
                        "late": b["late_hazard_present"],
                        "review": b["stop_review_recorders"],
                        "newest": expected["newest"],  # the writer's, below
                    }
                    assert got == expected, (run, number, minutes)
                    # The writer: blocked by a specialist's result at this instant or any later.
                    instants = {at} | {r["sampled"] for r in rows if r["sampled"] > at}
                    states = [_rules(rows, instant, 3) for instant in instants]
                    blocked = any(s["validated"] or s["pending"] or s["late"] for s in states)
                    state = await conn.fetchrow(
                        WQ_SOURCE_STATE_SQL, source, at, WQ_DECISION_GRADE_QUALITY_LIST
                    )
                    assert state["hazard_blocked"] is blocked, (run, number, minutes)
                    assert state["newest_hazard"] == expected["newest"], (run, number, minutes)
        finally:
            await conn.close()

    _run(case)


def test_source_shared_across_farms_requires_all_grants_on_record_and_replay(monkeypatch):
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "1")

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        actor = act(tenant)
        key = str(uuid.uuid4())
        body = {"sampled_at": (datetime.now(UTC) - timedelta(days=1)).isoformat(), "ec_ds_m": "2.2"}
        farms = [uuid.uuid4().hex for _ in range(2)]
        for farm in farms:
            await admin.execute(
                "INSERT INTO farms(farm_id,tenant_id,name) VALUES ($1,$2::uuid,'test')",
                farm,
                tenant,
            )
        await admin.execute(
            "INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha) VALUES($1,$2::uuid,$3,'test',1)",
            field,
            tenant,
            farms[0],
        )
        await admin.execute(
            "UPDATE irrigation_projects SET farm_id=$1 WHERE tenant_id=$2::uuid", farms[1], tenant
        )

        async def grant(who, farm):
            await admin.execute(
                "INSERT INTO farm_access_grants(tenant_id,user_id,farm_id,is_active,granted_by) VALUES($1::uuid,$2,$3,true,'test')",
                tenant,
                who,
                farm,
            )

        await grant(actor, farms[1])
        assert (await _post(client, source, body, key)).status_code == 403
        await grant(actor, farms[0])
        accepted = await _post(client, source, body, key)
        assert accepted.status_code == 201, accepted.text
        act(tenant, role="owner")
        assert (await _post(client, source, body, key)).status_code == 409
        act(tenant, user_id=actor)
        assert (await _post(client, source, body, key)).json()["sample_id"] == accepted.json()[
            "sample_id"
        ]
        await admin.execute(
            "UPDATE farm_access_grants SET is_active=false WHERE tenant_id=$1::uuid AND farm_id=$2",
            tenant,
            farms[1],
        )
        assert (await _post(client, source, body, key)).status_code == 403
        assert (
            await admin.fetchval(
                "SELECT count(*) FROM irrigation_water_quality_samples WHERE water_source_id=$1::uuid",
                source,
            )
            == 1
        )

    _run(case)


async def _review_setup(admin, act, seed):
    tenant = str(uuid.uuid4())
    source, field = await seed(tenant)
    farm = uuid.uuid4().hex
    await admin.execute(
        "INSERT INTO farms(farm_id,tenant_id,name) VALUES ($1,$2::uuid,'A')", farm, tenant
    )
    await admin.execute(
        "INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha) "
        "VALUES($1,$2::uuid,$3,'North',1)",
        field,
        tenant,
        farm,
    )
    actor = act(tenant, role="manager")
    await admin.execute(
        "INSERT INTO farm_access_grants(tenant_id,user_id,farm_id,is_active,granted_by)"
        " VALUES ($1::uuid,$2,$3,true,'fixture')",
        tenant,
        actor,
        farm,
    )
    return tenant, actor, source, field, farm


async def _options(client, field):
    response = await client.get(f"/api/v1/fields/{field}/water-ledger?view=measurement_sources")
    assert response.status_code == 200, response.text
    return response.json()


def _reviewed(options, reading="4.2"):
    [source] = options["sources"]
    return {
        "field_id": options["field_id"],
        "expected_scope_digest": source["scope_digest"],
        "ec_unit": "dS/m",
        "above_limit": Decimal(reading) > Decimal(source["maximum_allowed_ec_ds_m"]),
        "sample": {
            "sampled_at": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
            "quality": "measured",
            "ec_ds_m": reading,
        },
    }


def test_reviewed_source_preserves_zero_blocks_above_limit_and_replays_once(monkeypatch):
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "1")

    async def case(client, admin, act, seed, read):
        tenant, actor, source, field, farm = await _review_setup(admin, act, seed)
        other, _ = await seed(tenant)
        options = await _options(client, field)
        assert options["actor_id"] == actor and options["tenant_id"] == tenant
        [choice] = options["sources"]
        assert choice["water_source_id"] == source
        assert choice["affected_fields"] == [{"field_id": field, "farm_id": farm, "name": "North"}]
        zero = _reviewed(options, "0")
        result = await _post(client, source, zero, str(uuid.uuid4()))
        assert result.status_code == 201, result.text
        assert result.json()["above_limit"] is False
        assert result.json()["decision_grade"] is False
        assert (
            await admin.fetchval(
                "SELECT ec_ds_m FROM irrigation_water_quality_samples WHERE id=$1::uuid",
                result.json()["sample_id"],
            )
            == 0
        )
        body, key = _reviewed(options), str(uuid.uuid4())
        assert (await _post(client, other, body, key)).status_code == 409
        assert (await _post(client, source, dict(body, above_limit=False), key)).status_code == 409
        accepted = await _post(client, source, body, key)
        assert accepted.status_code == 201, accepted.text
        out = accepted.json()
        assert out["above_limit"] is True and out["scope_digest"] == choice["scope_digest"]
        assert out["decision_grade"] is False and out["field_id"] == field
        assert (await _post(client, source, body, key)).json() == out
        [binding] = await read(tenant, field)
        assert binding["water_quality"] is None
        assert binding["unvalidated_hazard_present"] is True
        assert (
            await admin.fetchval(
                "SELECT count(*) FROM irrigation_water_quality_samples WHERE tenant_id=$1::uuid",
                tenant,
            )
            == 2
        )
        await admin.execute(
            "UPDATE farm_access_grants SET is_active=false WHERE tenant_id=$1::uuid", tenant
        )
        assert (await _post(client, source, body, key)).status_code == 403

    _run(case)


@pytest.mark.parametrize("enforce", ["0", "1"])
def test_reviewed_source_shared_farms_and_changed_target_fail_closed(monkeypatch, enforce):
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", enforce)

    async def case(client, admin, act, seed, read):
        tenant, actor, source, field, _ = await _review_setup(admin, act, seed)
        original = await _options(client, field)
        body = _reviewed(original)
        farm, shared = uuid.uuid4().hex, uuid.uuid4().hex
        await admin.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES ($1,$2::uuid,'B')", farm, tenant
        )
        await admin.execute(
            "INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha) "
            "VALUES($1,$2::uuid,$3,'South',2)",
            shared,
            tenant,
            farm,
        )
        await admin.execute(
            "INSERT INTO field_irrigation_source_assignments "
            "(tenant_id,field_id,water_source_id,status,priority,valid_from) "
            "VALUES($1::uuid,$2,$3::uuid,'active',1,now())",
            tenant,
            shared,
            source,
        )
        assert (await _options(client, field))["sources"] == []
        key = str(uuid.uuid4())
        assert (await _post(client, source, body, key)).status_code == 403
        await admin.execute(
            "INSERT INTO farm_access_grants(tenant_id,user_id,farm_id,is_active,granted_by)"
            " VALUES ($1::uuid,$2,$3,true,'fixture')",
            tenant,
            actor,
            farm,
        )
        assert (await _post(client, source, body, key)).status_code == 409
        reviewed = await _options(client, field)
        assert {r["name"] for r in reviewed["sources"][0]["affected_fields"]} == {"North", "South"}
        current = _reviewed(reviewed)
        await admin.execute(
            "UPDATE irrigation_water_sources SET maximum_allowed_ec_ds_m=5 WHERE id=$1::uuid",
            source,
        )
        assert (await _post(client, source, current, key)).status_code == 409
        final = _reviewed(await _options(client, field))
        await admin.execute(
            "UPDATE field_irrigation_source_assignments SET valid_to=now() WHERE field_id=$1", field
        )
        assert (await _options(client, field))["sources"] == []
        assert (await _post(client, source, final, key)).status_code == 409
        assert not await admin.fetchval(
            "SELECT count(*) FROM irrigation_water_quality_samples WHERE tenant_id=$1::uuid", tenant
        )

    _run(case)


def test_reviewed_source_requires_permission_identity_units_and_measurement_only():
    async def case(client, admin, act, seed, read):
        tenant, actor, source, field, _ = await _review_setup(admin, act, seed)
        route = f"/api/v1/fields/{field}/water-ledger?view=measurement_sources"
        assert (await client.get(route + "&from=2026-01-01")).status_code == 422
        body, key = _reviewed(await _options(client, field)), str(uuid.uuid4())
        assert (await _post(client, source, body)).status_code == 422
        assert (await _post(client, source, dict(body, ec_unit="μS/cm"), key)).status_code == 422
        certified = dict(body["sample"], quality="certified", laboratory="A", report_ref="R")
        assert (await _post(client, source, dict(body, sample=certified), key)).status_code == 422
        act(tenant, role="owner")
        assert (await _post(client, source, body, key)).status_code == 409
        act(tenant, role="worker", user_id=actor)
        assert (await client.get(route)).status_code == 403
        assert (await _post(client, source, body, key)).status_code == 403
        act(str(uuid.uuid4()), role="owner")
        assert (await client.get(route)).status_code == 404
        assert (await _post(client, source, body, key)).status_code == 409
        assert not await admin.fetchval(
            "SELECT count(*) FROM irrigation_water_quality_samples WHERE tenant_id=$1::uuid", tenant
        )

    _run(case)


def test_reviewed_source_rolls_back_when_grant_is_revoked_during_record(monkeypatch):
    """The second scope check is in the same transaction as the sample and command."""
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "0")

    async def case(client, admin, act, seed, read):
        from api.routers import irrigation

        tenant, _, source, field, _ = await _review_setup(admin, act, seed)
        body = _reviewed(await _options(client, field))
        key = str(uuid.uuid4())
        original = irrigation.record_water_quality

        async def revoke_during_insert(*args, **kwargs):
            result = await original(*args, **kwargs)
            await admin.execute(
                "UPDATE farm_access_grants SET is_active=false WHERE tenant_id=$1::uuid", tenant
            )
            return result

        with monkeypatch.context() as patch:
            patch.setattr(irrigation, "record_water_quality", revoke_during_insert)
            assert (await _post(client, source, body, key)).status_code == 403
        assert not await admin.fetchval(
            "SELECT count(*) FROM irrigation_water_quality_samples WHERE tenant_id=$1::uuid", tenant
        )
        await admin.execute(
            "UPDATE farm_access_grants SET is_active=true WHERE tenant_id=$1::uuid", tenant
        )
        assert (await _post(client, source, body, key)).status_code == 201

    _run(case)


def test_legacy_source_under_scope_keeps_its_digest_and_checks_new_project_field(monkeypatch):
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "1")

    async def case(client, admin, act, seed, read):
        tenant, _, source, field, _ = await _review_setup(admin, act, seed)
        body = _reviewed(await _options(client, field))["sample"]
        key = str(uuid.uuid4())
        result = await _post(client, source, body, key)
        assert result.status_code == 201, result.text
        assert "scope_digest" not in result.json()
        assert (await _post(client, source, body, key)).json() == result.json()
        await admin.execute(
            "UPDATE irrigation_projects SET field_id='missing' WHERE tenant_id=$1::uuid", tenant
        )
        assert (await _post(client, source, body, key)).status_code == 403
        assert (await _options(client, field))["sources"] == []

    _run(case)


def test_recommendation_uses_current_certified_ph_without_changing_actuation_or_granting_ec():
    async def case(client, admin, act, seed, read):
        from api.irrigation_runtime_orchestrator import _current_salinity_proof
        from api.platform_runtime import tenant_connection
        from api.recommendation_context_loader import read_field_inputs
        from api.recommendation_evidence import read_evidence
        from core.canonical_schemas import UserRole, UserSchema

        tenant, actor, source, field, _ = await _review_setup(admin, act, seed)
        user = UserSchema(actor, tenant, UserRole.MANAGER, "manager")
        sampled = datetime.now(UTC)

        async def observations(at):
            async with tenant_connection(user) as conn:
                inputs = await read_field_inputs(conn, user, field)
                validation, context = await read_evidence(
                    conn, inputs, {"season_id": None}, "wheat", at, indicators={}, district_id=None
                )
                proof = await _current_salinity_proof(conn, field_id=field, now=at)
                assert "certified_lab_ph" not in str(proof)
                return validation, context["observations"]

        unapproved = {"sampled_at": sampled.isoformat(), "quality": "measured", "ph": 7}
        assert (await _post(client, source, unapproved)).status_code == 201
        assert "I4" not in (await observations(sampled))[1]
        report = dict(unapproved, quality="certified", laboratory="A", report_ref="lab-17")
        response = await _post(client, source, report)
        assert response.status_code == 201, response.text
        sample_id = response.json()["sample_id"]
        validation, refs = await observations(sampled)
        assert refs["I4"] == sample_id and "I3" in validation["blocking_observables"]
        assert "I4" not in (await observations(sampled + timedelta(days=32)))[1]

        # A newer certified EC report cannot borrow pH from the older one.
        next_at = sampled + timedelta(seconds=1)
        newer = await _post(client, source, _certified(next_at, "1.2"))
        assert newer.status_code == 201
        validation, refs = await observations(next_at)
        assert refs["I3"] == newer.json()["sample_id"] and "I4" in validation["missing_supported"]

    _run(case)


def test_same_time_lab_ph_conflicts_do_not_inherit_the_ec_tiebreaker():
    async def case(client, admin, act, seed, read):
        from api.irrigation_runtime_orchestrator import _current_salinity_proof
        from api.platform_runtime import tenant_connection
        from core.canonical_schemas import UserRole, UserSchema

        tenant, actor, source, field, _ = await _review_setup(admin, act, seed)
        user = UserSchema(actor, tenant, UserRole.MANAGER, "manager")
        at = datetime.now(UTC)

        async def verdict():
            async with tenant_connection(user) as conn:
                proof = await _current_salinity_proof(
                    conn, field_id=field, now=at, include_lab_ph=True
                )
                [row] = proof["source_verdicts"]
                return row

        first = await _post(client, source, _certified(at, "1", ph="0"))
        assert first.status_code == 201 and (await verdict())["certified_lab_ph"] == 0
        second = await _post(client, source, _certified(at, "2", ph="7"))
        assert second.status_code == 201
        row = await verdict()
        assert row["water_ec_ds_m"] == 2 and row["status"] == "clear"
        assert row["certified_lab_ph"] is None

    _run(case)


def test_approved_correction_replaces_ph_instead_of_creating_a_conflict():
    async def case(client, admin, act, seed, read):
        from api.irrigation_runtime_orchestrator import _current_salinity_proof
        from api.platform_runtime import tenant_connection
        from core.canonical_schemas import UserRole, UserSchema

        tenant, actor, source, field, _ = await _review_setup(admin, act, seed)
        user = UserSchema(actor, tenant, UserRole.MANAGER, "manager")
        at = datetime.now(UTC)
        recorded = (await _post(client, source, _certified(at, "1", ph="7"))).json()
        correction = _certified(at, "1", ph="6", corrects_sample_id=recorded["sample_id"])
        proposed = (await _post(client, source, correction)).json()
        assert proposed["pending_second_approval"] is True
        act(tenant, role="owner")
        approved = await _post(client, source, {"approves_sample_id": proposed["sample_id"]})
        assert approved.status_code == 201, approved.text
        async with tenant_connection(user) as conn:
            proof = await _current_salinity_proof(conn, field_id=field, now=at, include_lab_ph=True)
            [row] = proof["source_verdicts"]
            assert row["certified_lab_ph"] == 6
            assert row["water_quality_sample_id"] == approved.json()["sample_id"]

    _run(case)
