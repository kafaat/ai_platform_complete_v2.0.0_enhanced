"""H5.1 — live PostgreSQL certification of the server-authoritative field↔water-source binding.

Runs only under ``pytest -m integration`` and drives the REAL resolver
(``api.irrigation_source_binding.resolve_active_bindings``) plus the REAL gate
(``evaluate_water_salinity_gate``) against the REAL v214/v168/v170 tables, as a restricted
NOSUPERUSER/NOBYPASSRLS app role, to certify what the pure/static tests cannot:

  * the active binding for a field resolves the correct source + its EC limit from SoR;
  * the decision-grade sample filter is enforced in SQL — an estimated/measured-only source
    yields no decision-grade sample (and the gate blocks WATER_QUALITY_NOT_DECISION_GRADE),
    while a field_validated / certified sample is selected and clears;
  * suspended bindings and expired validity windows are NOT resolved;
  * FORCE RLS isolates a tenant's bindings — tenant A cannot see tenant B's binding;
  * an unbound field resolves to an empty list (the honest "no limit to enforce" path).

Requires (env), mirroring the IRR-F01 certification pattern:
  TEST_DATABASE_URL        — app-role DSN (NOSUPERUSER, NOBYPASSRLS, NOINHERIT), TCP.
  TEST_DATABASE_ADMIN_URL  — owner/superuser DSN, used ONLY to seed dependency rows across tenants.
  H51_CERTIFICATION_REQUIRED=1 — turn every skip (no DB, no driver, no admin DSN, wrong role,
                                 missing migration) into a HARD failure; no green-but-skipped cert.
The database must already have migrations through v312 applied.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

pytestmark = pytest.mark.integration

CERTIFICATION_REQUIRED = os.getenv("H51_CERTIFICATION_REQUIRED") == "1"

# The resolver + policy live in the platform's api package (pure, no FastAPI import chain).
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))

try:
    import asyncpg
except ImportError:  # pragma: no cover - driver presence is environment-dependent
    asyncpg = None
    if CERTIFICATION_REQUIRED:
        raise

from api.canonical_well_capability import (  # noqa: E402
    WATER_QUALITY_NOT_DECISION_GRADE,
    WATER_QUALITY_REQUIRED,
    evaluate_water_salinity_gate,
)
from api.irrigation_source_binding import (  # noqa: E402
    resolve_active_bindings,
    summarize_blend_water_quality,
)

APP_URL = os.getenv("TEST_DATABASE_URL", "").strip()
ADMIN_URL = os.getenv("TEST_DATABASE_ADMIN_URL", "").strip() or APP_URL


def _skip_or_fail(reason: str) -> None:
    if CERTIFICATION_REQUIRED:
        raise AssertionError(f"H5.1 certification required but unavailable: {reason}")
    pytest.skip(reason)


@pytest.fixture(autouse=True)
def _require_live_database() -> None:
    """Check the environment when a test runs, never at import.

    S1 F3: the checks used to run at module level with ``allow_module_level=True``. pytest
    imports every file under ``testpaths`` before ``-m`` deselects anything, so each
    ``-m unit`` stage reported this integration-only file as *skipped* although none of its
    tests was selected. Here the file is simply deselected under ``-m unit``; under
    ``-m integration`` the same reasons still skip, and ``H51_CERTIFICATION_REQUIRED=1``
    still turns each of them into a hard failure.
    """
    if asyncpg is None:
        _skip_or_fail("asyncpg not installed")
    if not APP_URL:
        _skip_or_fail("TEST_DATABASE_URL not set")


async def _connect(url: str):
    return await asyncpg.connect(url, statement_cache_size=0)


async def _assert_app_role_restricted(app) -> None:
    flags = await app.fetchrow(
        "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
    )
    if flags is None or flags["rolsuper"] or flags["rolbypassrls"]:
        _skip_or_fail(
            f"app role is not NOSUPERUSER/NOBYPASSRLS (RLS would not be exercised): {flags}"
        )


async def _seed_source(admin, tenant: str, *, ec_limit: float | None) -> str:
    """Seed a project + water source for a tenant (admin bypasses RLS). Returns source id."""
    project_id = str(uuid4())
    source_id = str(uuid4())
    await admin.execute(
        "INSERT INTO irrigation_projects (id, tenant_id, name) VALUES ($1,$2,$3)",
        project_id,
        tenant,
        "h51-proj",
    )
    await admin.execute(
        "INSERT INTO irrigation_water_sources "
        "(id, tenant_id, project_id, source_type, name, maximum_allowed_ec_ds_m) "
        "VALUES ($1,$2,$3,'well','h51-src',$4)",
        source_id,
        tenant,
        project_id,
        ec_limit,
    )
    return source_id


async def _add_sample(
    admin, tenant, source_id, *, ec, quality, days_ago=10, sampled_at=None
) -> str:
    sample_id = await admin.fetchval(
        "INSERT INTO irrigation_water_quality_samples "
        "(tenant_id, water_source_id, sampled_at, ec_ds_m, quality) VALUES ($1,$2,$3,$4,$5) "
        "RETURNING id",
        tenant,
        source_id,
        sampled_at if sampled_at is not None else datetime.now(UTC) - timedelta(days=days_ago),
        ec,
        quality,
    )
    return str(sample_id)


async def _bind(
    admin,
    tenant,
    field_id,
    source_id,
    *,
    status="active",
    priority=1,
    valid_from_days=1,
    valid_to_days=None,
) -> None:
    await admin.execute(
        "INSERT INTO field_irrigation_source_assignments "
        "(tenant_id, field_id, water_source_id, status, priority, valid_from, valid_to) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7)",
        tenant,
        field_id,
        source_id,
        status,
        priority,
        datetime.now(UTC) - timedelta(days=valid_from_days),
        None if valid_to_days is None else datetime.now(UTC) + timedelta(days=valid_to_days),
    )


async def _resolve_as_tenant(app, tenant, field_id):
    await app.execute("SELECT set_config('app.current_tenant', $1, false)", tenant)
    return await resolve_active_bindings(app, field_id, now=datetime.now(UTC))


@pytest.mark.asyncio
async def test_binding_evidence_for_a_blend_uses_one_statement():
    app = await _connect(APP_URL)
    admin = await _connect(ADMIN_URL)
    try:
        await _assert_app_role_restricted(app)
        tenant, other = str(uuid4()), str(uuid4())
        field = f"h51-{uuid4()}"
        now = datetime.now(UTC)

        async def read(scope):
            await app.execute("SELECT set_config('app.current_tenant', $1, false)", scope)
            commands = []
            with app.query_logger(commands.append):
                rows = await resolve_active_bindings(app, field, now=now)
            await asyncio.sleep(0)  # asyncpg schedules query logger callbacks with call_soon.
            assert len(commands) == 1, [cmd.query for cmd in commands]
            return rows

        assert await read(tenant) == []
        sources = [await _seed_source(admin, tenant, ec_limit=3) for _ in range(6)]
        priorities = [3, 2, 1, 1, 1, 3]
        for source, priority in zip(sources, priorities, strict=True):
            await _bind(admin, tenant, field, source, priority=priority)

        absent = await read(tenant)
        assert [row["water_source_id"] for row in absent] == [
            source for _, source in sorted(zip(priorities, sources, strict=True))
        ]
        assert all(row["water_quality"] is None for row in absent)
        assert all(row["non_decision_grade_sample_present"] is False for row in absent)

        # A newer measured sample cannot displace a certified one, but a newer decision-grade
        # sample with missing EC must reach the gate as stored. Future observations are
        # outside the evaluation time and cannot displace an eligible past sample.
        past = now - timedelta(days=4)
        past_ids = [
            await _add_sample(admin, tenant, source, ec=1, quality="certified", sampled_at=past)
            for source in sources[:3]
        ]
        await _add_sample(admin, tenant, sources[0], ec=5, quality="measured", days_ago=1)
        missing_id = await _add_sample(
            admin, tenant, sources[1], ec=None, quality="field_validated", sampled_at=now
        )
        # A same-time low EC cannot override missing decision-grade evidence.
        await _add_sample(admin, tenant, sources[1], ec=1, quality="certified", sampled_at=now)
        future = now + timedelta(days=1)
        await _add_sample(admin, tenant, sources[2], ec=4, quality="certified", sampled_at=future)
        await _add_sample(admin, tenant, sources[3], ec=1, quality="estimated")
        tie_ids = [
            await _add_sample(admin, tenant, sources[4], ec=ec, quality="certified", sampled_at=now)
            for ec in (1, 6)
        ]

        # Another tenant uses the same field label and has its own source and evidence.
        foreign = await _seed_source(admin, other, ec_limit=2)
        await _bind(admin, other, field, foreign)
        foreign_id = await _add_sample(admin, other, foreign, ec=7, quality="certified")

        mixed = {row["water_source_id"]: row for row in await read(tenant)}
        assert set(mixed) == set(sources)
        assert [mixed[source]["water_quality_sample_id"] for source in sources] == [
            past_ids[0],
            missing_id,
            past_ids[2],
            None,
            tie_ids[1],
            None,
        ]
        qualities = [mixed[source]["water_quality"] for source in sources]
        assert qualities[0]["quality"] == "certified" and qualities[0]["ec_ds_m"] == 1
        assert qualities[1] == {
            "ec_ds_m": None,
            "sampled_at": now.isoformat(),
            "quality": "field_validated",
            "sodium_meq_l": None,
            "calcium_meq_l": None,
            "magnesium_meq_l": None,
            "boron_mg_l": None,
            "chloride_mg_l": None,
        }
        assert qualities[2] == {
            "ec_ds_m": 1,
            "sampled_at": past.isoformat(),
            "quality": "certified",
            "sodium_meq_l": None,
            "calcium_meq_l": None,
            "magnesium_meq_l": None,
            "boron_mg_l": None,
            "chloride_mg_l": None,
        }
        assert qualities[3] is None
        # Equal-time conflicting evidence must not permit the lower EC to clear the gate.
        assert qualities[4]["sampled_at"] == now.isoformat() and qualities[4]["ec_ds_m"] == 6
        for index in (1, 4):
            row = mixed[sources[index]]
            gate = evaluate_water_salinity_gate(
                maximum_allowed_ec_ds_m=row["maximum_allowed_ec_ds_m"],
                water_quality=row["water_quality"],
                now=now,
                require_decision_grade=True,
            )
            assert gate["status"] == "blocked", gate
        assert qualities[5] is None
        assert [
            source for source in sources if mixed[source]["non_decision_grade_sample_present"]
        ] == [sources[3]]
        foreign_rows = await read(other)
        assert [row["water_source_id"] for row in foreign_rows] == [foreign]
        assert foreign_rows[0]["water_quality"]["ec_ds_m"] == 7
        assert foreign_rows[0]["water_quality_sample_id"] == foreign_id
    finally:
        await app.close()
        await admin.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected_sar", "expected_flag", "expected_reason"),
    [
        ("past_and_future", 2.0, False, None),
        ("future_certified_only", None, False, WATER_QUALITY_REQUIRED),
        ("future_measured_only", None, False, WATER_QUALITY_REQUIRED),
        ("at_cutoff", 3.0, False, None),
        ("past_measured_future_certified", None, True, WATER_QUALITY_NOT_DECISION_GRADE),
        ("no_observations", None, False, WATER_QUALITY_REQUIRED),
    ],
)
async def test_binding_samples_are_as_of_evaluation_time(
    case, expected_sar, expected_flag, expected_reason
):
    """The evaluation instant governs both observation and lower-grade presence."""
    app = await _connect(APP_URL)
    admin = await _connect(ADMIN_URL)
    try:
        await _assert_app_role_restricted(app)
        now = datetime(2026, 1, 10, tzinfo=UTC)
        tenant = str(uuid4())
        field = f"h51-time-{uuid4()}"
        src = await _seed_source(admin, tenant, ec_limit=3.0)
        await admin.execute(
            """INSERT INTO field_irrigation_source_assignments
               (tenant_id,field_id,water_source_id,valid_from,mixing_ratio)
               VALUES($1,$2,$3,$4,1)""",
            tenant,
            field,
            src,
            now - timedelta(days=30),
        )

        async def sample(at, grade, sodium):
            await admin.execute(
                """INSERT INTO irrigation_water_quality_samples
                   (tenant_id, water_source_id, sampled_at, ec_ds_m, quality,
                    sodium_meq_l, calcium_meq_l, magnesium_meq_l)
                   VALUES($1,$2,$3,1,$4,$5,1,1)""",
                tenant,
                src,
                at,
                grade,
                sodium,
            )

        past = now - timedelta(days=8)
        future = now + timedelta(days=10)
        if case in {"past_and_future", "at_cutoff"}:
            await sample(past, "certified", 2)
        if case in {
            "past_and_future",
            "future_certified_only",
            "past_measured_future_certified",
            "at_cutoff",
        }:
            await sample(future, "certified", 8)
        if case == "future_measured_only":
            await sample(future, "measured", 8)
        if case == "past_measured_future_certified":
            await sample(past, "measured", 2)
        if case == "at_cutoff":
            await sample(now, "certified", 3)
        await app.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)
        bindings = await resolve_active_bindings(app, field, now=now)
        assert len(bindings) == 1
        b = bindings[0]
        blend = summarize_blend_water_quality(bindings)
        assert blend["sar"]["value"] == expected_sar
        assert b["non_decision_grade_sample_present"] is expected_flag
        if expected_sar is None:
            assert b["water_quality"] is None
            assert blend["ec_ds_m"]["value"] is None
        else:
            assert (
                b["water_quality"]["sampled_at"]
                == (now if case == "at_cutoff" else past).isoformat()
            )
        gate = evaluate_water_salinity_gate(
            maximum_allowed_ec_ds_m=b["maximum_allowed_ec_ds_m"],
            water_quality=b["water_quality"],
            now=now,
            require_decision_grade=True,
            non_decision_grade_sample_present=b["non_decision_grade_sample_present"],
        )
        if expected_reason is None:
            assert gate["status"] == "clear", gate
        else:
            assert gate["status"] == "blocked" and expected_reason in gate["blocking_reasons"], gate
        assert blend["gate_effect"] == "advisory_worst_source_gate_unchanged"
    finally:
        await app.close()
        await admin.close()


async def _bind_blend_source(admin, scope, field, valid_from, ratio):
    src = await _seed_source(admin, scope, ec_limit=3)
    await admin.execute(
        """INSERT INTO field_irrigation_source_assignments
           (tenant_id,field_id,water_source_id,valid_from,mixing_ratio)
           VALUES($1,$2,$3,$4,$5)""",
        scope,
        field,
        src,
        valid_from,
        ratio,
    )
    return src


@pytest.mark.asyncio
async def test_blend_uses_selected_boron_and_chloride_with_only_v170_sample_columns():
    """Keep measured zeros and unknowns distinct even before v312 adds Na/Ca/Mg."""
    app = await _connect(APP_URL)
    admin = await _connect(ADMIN_URL)
    try:
        await _assert_app_role_restricted(app)
        tenant, other = str(uuid4()), str(uuid4())
        field = f"h51-trace-{uuid4()}"
        now = datetime.now(UTC)
        past = now - timedelta(hours=4)

        async def sample(scope, src, at, ec, boron, chloride, grade="certified"):
            await admin.execute(
                """INSERT INTO irrigation_water_quality_samples
                   (tenant_id,water_source_id,sampled_at,ec_ds_m,boron_mg_l,chloride_mg_l,quality)
                   VALUES($1,$2,$3,$4,$5,$6,$7)""",
                scope,
                src,
                at,
                ec,
                boron,
                chloride,
                grade,
            )

        async def bind(scope, ratio, ec, boron, chloride):
            src = await _bind_blend_source(admin, scope, field, past, ratio)
            await sample(scope, src, past, ec, boron, chloride)
            return src

        first = await bind(tenant, 0.25, 1, 0, 40)
        second = await bind(tenant, 0.75, 3, 0.8, 120)
        await bind(other, 1, 2, 8, 900)
        await sample(tenant, first, now, 1, 8, 800, grade="measured")
        await sample(tenant, second, now + timedelta(hours=1), 2, 9, 900)

        assert await resolve_active_bindings(app, field, now=now) == []
        await app.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)
        rows = await resolve_active_bindings(app, field, now=now)
        assert {row["water_source_id"] for row in rows} == {first, second}
        blend = summarize_blend_water_quality(rows)
        assert blend["ec_ds_m"]["value"] == pytest.approx(2.5)
        assert blend["sar"]["value"] is None
        assert blend["boron_mg_l"] == pytest.approx(0.6)
        assert blend["chloride_mg_l"] == pytest.approx(100)

        # A newer sample supersedes the whole row. Only chloride remains computable.
        await sample(tenant, second, now, 3, None, 0)
        blend = summarize_blend_water_quality(await resolve_active_bindings(app, field, now=now))
        assert blend["boron_mg_l"] is None
        assert blend["chloride_mg_l"] == pytest.approx(10)
        await app.execute("SELECT set_config('app.current_tenant',$1,false)", other)
        blend = summarize_blend_water_quality(await resolve_active_bindings(app, field, now=now))
        assert (blend["boron_mg_l"], blend["chloride_mg_l"]) == (8, 900)
    finally:
        await app.close()
        await admin.close()


@pytest.mark.asyncio
async def test_planting_water_evidence_preserves_scope_samples_and_worst_source_gate():
    from api.routers.crop_suitability import read_water

    app = await _connect(APP_URL)
    admin = await _connect(ADMIN_URL)
    try:
        await _assert_app_role_restricted(app)
        tenant, other = str(uuid4()), str(uuid4())
        field = f"h51-plant-{uuid4()}"
        now = datetime.now(UTC)
        past = now - timedelta(hours=4)

        async def sample(scope, src, at, ec, sodium, calcium, boron, chloride):
            sample_id = await admin.fetchval(
                """INSERT INTO irrigation_water_quality_samples
                   (tenant_id,water_source_id,sampled_at,quality,ec_ds_m,sodium_meq_l,
                    calcium_meq_l,magnesium_meq_l,boron_mg_l,chloride_mg_l)
                   VALUES($1,$2,$3,'certified',$4,$5,$6,1,$7,$8) RETURNING id""",
                scope,
                src,
                at,
                ec,
                sodium,
                calcium,
                boron,
                chloride,
            )
            return str(sample_id)

        async def read(scope):
            await app.execute("SELECT set_config('app.current_tenant',$1,false)", scope)
            return await read_water(app, field, now=now)

        first = await _bind_blend_source(admin, tenant, field, past, 0.25)
        second = await _bind_blend_source(admin, tenant, field, past, 0.75)
        foreign = await _bind_blend_source(admin, other, field, past, 1)
        first_id = await sample(tenant, first, past, 1, 1, 7, 0.2, 40)
        second_id = await sample(tenant, second, past, 2, 5, 1, 0.6, 120)
        foreign_id = await sample(other, foreign, past, 1, 0, 1, 0, 0)
        unbound = await read(str(uuid4()))
        assert unbound["status"] == "UNKNOWN"
        assert unbound["samples"] == []
        assert all(value is None for value in unbound["values"].values())

        evidence = await read(tenant)
        assert evidence["status"] == "AVAILABLE"
        assert evidence["values"] == pytest.approx(
            {"ecw_ds_m": 1.75, "sar": 4 / (1.75**0.5), "boron_mg_l": 0.5, "chloride_mg_l": 100}
        )
        assert {
            (s["water_source_id"], s["water_quality_sample_id"], s["sampled_at"])
            for s in evidence["samples"]
        } == {(first, first_id, past.isoformat()), (second, second_id, past.isoformat())}

        # A quarter of the water at EC 5 leaves the blend at 2.75, below the source limit.
        await sample(tenant, first, now, 5, 1, 7, 0.2, 40)
        blocked = await read(tenant)
        assert blocked["values"]["ecw_ds_m"] == pytest.approx(2.75)
        assert blocked["status"] == "BLOCKED"
        independent = await read(other)
        assert independent["status"] == "AVAILABLE"
        assert [s["water_quality_sample_id"] for s in independent["samples"]] == [foreign_id]
        assert independent["values"]["sar"] == 0

        # An unresolved, lower-grade hazard blocks even while the selected sample is safe.
        await _add_sample(admin, other, foreign, ec=4, quality="measured", sampled_at=now)
        hazard = await read(other)
        assert hazard["samples"][0]["water_quality_sample_id"] == foreign_id
        assert hazard["status"] == "BLOCKED"
    finally:
        await app.close()
        await admin.close()


@pytest.mark.asyncio
async def test_selected_observed_ions_reach_blend_under_rls():
    """Exercise sample SQL, tenant scope, and the advisory blend without a fake connection."""
    app = await _connect(APP_URL)
    admin = await _connect(ADMIN_URL)
    try:
        await _assert_app_role_restricted(app)
        now = datetime(2026, 1, 10, tzinfo=UTC)
        tenant, other = str(uuid4()), str(uuid4())
        field = f"h51-ions-{uuid4()}"
        sources = [await _seed_source(admin, tenant, ec_limit=3) for _ in range(2)]
        foreign = await _seed_source(admin, other, ec_limit=3)

        async def bind(scope, src, ratio):
            await admin.execute(
                """INSERT INTO field_irrigation_source_assignments
                   (tenant_id,field_id,water_source_id,valid_from,mixing_ratio)
                   VALUES($1,$2,$3,$4,$5)""",
                scope,
                field,
                src,
                now - timedelta(days=30),
                ratio,
            )

        async def sample(scope, src, at, ec, sodium, calcium, magnesium, grade="certified"):
            await admin.execute(
                """INSERT INTO irrigation_water_quality_samples
                   (tenant_id,water_source_id,sampled_at,ec_ds_m,quality,
                    sodium_meq_l,calcium_meq_l,magnesium_meq_l)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$8)""",
                scope,
                src,
                at,
                ec,
                grade,
                sodium,
                calcium,
                magnesium,
            )

        for src in sources:
            await bind(tenant, src, 0.5)
        await bind(other, foreign, 1)
        past = now - timedelta(days=3)
        await sample(tenant, sources[0], past, 1, 2, 1, 1)
        await sample(tenant, sources[1], past, 3, 8, 2, 1)
        await sample(other, foreign, past, 2, 0, 1, 1)

        async def read(scope):
            await app.execute("SELECT set_config('app.current_tenant',$1,false)", scope)
            return await resolve_active_bindings(app, field, now=now)

        rows = await read(tenant)
        by_source = {row["water_source_id"]: row for row in rows}
        assert set(by_source) == set(sources)
        assert by_source[sources[0]]["water_quality"]["sodium_meq_l"] == 2
        blend = summarize_blend_water_quality(rows)
        assert blend["ec_ds_m"]["value"] == pytest.approx(2)
        assert blend["sar"]["value"] == pytest.approx(5 / (1.25**0.5), abs=0.01)
        assert blend["gate_effect"] == "advisory_worst_source_gate_unchanged"

        foreign_rows = await read(other)
        assert [row["water_source_id"] for row in foreign_rows] == [foreign]
        assert summarize_blend_water_quality(foreign_rows)["sar"]["value"] == 0
        assert await read(str(uuid4())) == []

        # A newer certified sample with a missing ion must not borrow the older observation.
        await sample(tenant, sources[1], now, 3, 8, 2, None)
        rows = await read(tenant)
        by_source = {row["water_source_id"]: row for row in rows}
        assert by_source[sources[1]]["water_quality"]["magnesium_meq_l"] is None
        blend = summarize_blend_water_quality(rows)
        assert blend["sar"]["value"] is None
        assert blend["ec_ds_m"]["value"] == pytest.approx(2)

        # Invalid non-finite or negative observations are refused by the actual DB constraint.
        for bad in (Decimal("NaN"), Decimal("Infinity"), Decimal("-1")):
            with pytest.raises(asyncpg.CheckViolationError):
                await sample(tenant, sources[1], now, 3, 8, 2, bad)

        # Finite NUMERIC values outside binary64 range stay in the database, without
        # supplying invented concentrations to SAR. Read each sample at its evaluation time.
        for days_ago, value in [(1, Decimal("1e1000")), (2, Decimal("1e-1000"))]:
            sampled_at = now - timedelta(days=days_ago)
            await sample(tenant, sources[1], sampled_at, 3, 8, 2, value)
            rows = await resolve_active_bindings(app, field, now=sampled_at)
            by_source = {row["water_source_id"]: row for row in rows}
            quality = by_source[sources[1]]["water_quality"]
            assert quality["sampled_at"] == sampled_at.isoformat()
            assert quality["magnesium_meq_l"] is None
            assert summarize_blend_water_quality(rows)["sar"]["value"] is None
    finally:
        await app.close()
        await admin.close()


def test_h51_field_source_binding_live_pg() -> None:
    async def _run() -> None:
        app = await _connect(APP_URL)
        admin = await _connect(ADMIN_URL)
        try:
            await _assert_app_role_restricted(app)
            tenant_a = str(uuid4())
            tenant_b = str(uuid4())

            # 1) Decision-grade (field_validated) sample below the limit → resolves + gate clear.
            fid = f"h51-{uuid4().hex[:8]}"
            src = await _seed_source(admin, tenant_a, ec_limit=3.0)
            await _add_sample(admin, tenant_a, src, ec=2.4, quality="field_validated")
            b = await _resolve_as_tenant(app, tenant_a, fid)  # no binding yet
            assert b == [], "unbound field must resolve to empty (no limit to enforce)"
            await _bind(admin, tenant_a, fid, src)
            b = await _resolve_as_tenant(app, tenant_a, fid)
            assert len(b) == 1 and b[0]["water_source_id"] == src, b
            assert b[0]["maximum_allowed_ec_ds_m"] == 3.0
            assert b[0]["water_quality"]["quality"] == "field_validated"
            gate = evaluate_water_salinity_gate(
                maximum_allowed_ec_ds_m=b[0]["maximum_allowed_ec_ds_m"],
                water_quality=b[0]["water_quality"],
                require_decision_grade=True,
                non_decision_grade_sample_present=b[0]["non_decision_grade_sample_present"],
            )
            assert gate["status"] == "clear", gate

            # 2) estimated/measured-only source → NO decision-grade sample selected, flag set,
            #    gate blocks NOT_DECISION_GRADE (the SQL tier filter is real).
            fid2 = f"h51-{uuid4().hex[:8]}"
            src2 = await _seed_source(admin, tenant_a, ec_limit=3.0)
            await _add_sample(admin, tenant_a, src2, ec=1.0, quality="estimated", days_ago=2)
            await _add_sample(admin, tenant_a, src2, ec=1.1, quality="measured", days_ago=1)
            await _bind(admin, tenant_a, fid2, src2)
            b2 = await _resolve_as_tenant(app, tenant_a, fid2)
            assert b2[0]["water_quality"] is None, b2
            assert b2[0]["non_decision_grade_sample_present"] is True
            gate2 = evaluate_water_salinity_gate(
                maximum_allowed_ec_ds_m=b2[0]["maximum_allowed_ec_ds_m"],
                water_quality=b2[0]["water_quality"],
                require_decision_grade=True,
                non_decision_grade_sample_present=b2[0]["non_decision_grade_sample_present"],
            )
            assert gate2["status"] == "blocked"
            assert WATER_QUALITY_NOT_DECISION_GRADE in gate2["blocking_reasons"]

            # 2b) A later certified sample on the SAME source IS selected (maps to laboratory_verified).
            await _add_sample(admin, tenant_a, src2, ec=2.0, quality="certified", days_ago=0)
            b2b = await _resolve_as_tenant(app, tenant_a, fid2)
            assert b2b[0]["water_quality"]["quality"] == "certified", b2b

            # 3) suspended binding + expired-window binding are NOT resolved.
            fid3 = f"h51-{uuid4().hex[:8]}"
            src3 = await _seed_source(admin, tenant_a, ec_limit=2.0)
            await _bind(admin, tenant_a, fid3, src3, status="suspended")
            assert await _resolve_as_tenant(app, tenant_a, fid3) == [], "suspended must not resolve"
            fid4 = f"h51-{uuid4().hex[:8]}"
            src4 = await _seed_source(admin, tenant_a, ec_limit=2.0)
            # valid window entirely in the past (valid_to before now).
            await admin.execute(
                "INSERT INTO field_irrigation_source_assignments "
                "(tenant_id, field_id, water_source_id, valid_from, valid_to) VALUES ($1,$2,$3,$4,$5)",
                tenant_a,
                fid4,
                src4,
                datetime.now(UTC) - timedelta(days=10),
                datetime.now(UTC) - timedelta(days=1),
            )
            assert await _resolve_as_tenant(app, tenant_a, fid4) == [], (
                "expired window must not resolve"
            )

            # 4) RLS isolation: tenant B's binding is invisible to tenant A (same field_id).
            shared_fid = f"h51-{uuid4().hex[:8]}"
            src_b = await _seed_source(admin, tenant_b, ec_limit=1.0)
            await _bind(admin, tenant_b, shared_fid, src_b)
            assert await _resolve_as_tenant(app, tenant_a, shared_fid) == [], "cross-tenant leak!"
            seen_b = await _resolve_as_tenant(app, tenant_b, shared_fid)
            assert len(seen_b) == 1 and seen_b[0]["water_source_id"] == src_b
        finally:
            await app.close()
            await admin.close()

    asyncio.run(_run())


@pytest.mark.asyncio
async def test_shared_aquifer_blocks_both_pivots_and_leaves_other_sources_available():
    from api.irrigation_source_binding import aquifer_allocation_blocker

    admin = await _connect(ADMIN_URL)
    app = await _connect(APP_URL)
    try:
        await _assert_app_role_restricted(app)
        tenant, other = str(uuid4()), str(uuid4())
        fields = [f"pivot-{uuid4()}" for _ in range(2)]
        now = datetime.now(UTC)
        for i in range(6):
            src = await _seed_source(admin, tenant, ec_limit=None)
            await admin.execute(
                """UPDATE irrigation_water_sources SET evidence =
                   jsonb_build_object('aquifer_safe_yield', jsonb_build_object(
                       'aquifer_id','synthetic-aquifer','sustainable_abstraction_lps',30,
                       'issuer','source-self-report','status','approved','water_source_id',id))
                   WHERE id=$1""",
                src,
            )
            await _bind(admin, tenant, fields[i % 2], src)
        canal = await _seed_source(admin, tenant, ec_limit=None)
        await admin.execute(
            "UPDATE irrigation_water_sources SET source_type='canal' WHERE id=$1", canal
        )
        canal_field = f"canal-{uuid4()}"
        await _bind(admin, tenant, canal_field, canal)
        future = f"future-{uuid4()}"
        await _bind(admin, tenant, future, src, valid_from_days=-1)
        await app.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)

        async def reason(field, days=3, scope=tenant):
            return await aquifer_allocation_blocker(
                app, field, tenant_id=scope, start=now, end=now + timedelta(days=days)
            )

        for field in fields:
            assert len(await resolve_active_bindings(app, field, now=now)) == 3
            assert await reason(field) == "AQUIFER_ALLOCATION_UNVERIFIED"
        assert await reason(canal_field) is None
        assert await reason(future, days=0.5) is None
        assert await reason(future, days=3) == "AQUIFER_ALLOCATION_UNVERIFIED"
        assert await reason(fields[0], scope=other) == "water_source_binding_unresolved"
        await app.execute("SELECT set_config('app.current_tenant',$1,false)", other)
        assert await reason(fields[0], scope=other) is None
    finally:
        await app.close()
        await admin.close()


@pytest.mark.asyncio
async def test_operational_http_well_gate_precedes_daily_submit_and_hourly_persistence(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api import irrigation_runtime_orchestrator as runtime
    from api import main as platform
    from api.routers import irrigation_mpc as route
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    tenant = str(uuid4())
    admin = await _connect(ADMIN_URL)
    pool = await asyncpg.create_pool(APP_URL, min_size=1, max_size=2, statement_cache_size=0)
    fields = [f"pivot-{uuid4()}" for _ in range(2)]
    try:
        async with pool.acquire() as conn:
            await _assert_app_role_restricted(conn)
        for field in fields:
            await admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
                field,
                tenant,
            )
        for i in range(6):
            source = await _seed_source(admin, tenant, ec_limit=None)
            await _bind(admin, tenant, fields[i % 2], source)

        monkeypatch.setattr(platform, "_DB_POOL", pool)
        monkeypatch.setattr(route, "bridge_enabled", lambda: True)
        emit = AsyncMock(side_effect=AssertionError("blocked decision reached the bridge"))
        persist = AsyncMock(side_effect=AssertionError("blocked well schedule reached persistence"))
        monkeypatch.setattr(route, "emit_mpc_candidate", emit)
        monkeypatch.setattr(runtime, "_persist_schedule", persist)
        app = FastAPI()
        app.include_router(route.router)
        app.dependency_overrides[route.get_current_user] = lambda: SimpleNamespace(
            tenant_id=tenant, user_id=1, role="owner"
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for field in fields:
                for endpoint, payload in (
                    ("recommendation", {"submit": True}),
                    ("hourly-recommendation", {"persist": True}),
                ):
                    response = await client.post(
                        f"/api/v1/fields/{field}/irrigation/mpc/{endpoint}", json=payload
                    )
                    assert response.status_code == 200
                    result = response.json()
                    assert result["status"] == "blocked"
                    assert result["reason"] == "AQUIFER_ALLOCATION_UNVERIFIED"
                    assert "decision" not in result and "actions" not in result
        emit.assert_not_awaited()
        persist.assert_not_awaited()
    finally:
        await pool.close()
        await admin.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("binding_state", ["missing", "expired"])
async def test_current_season_well_graph_remains_blocked_without_active_assignment(binding_state):
    """Exercise the persisted-graph fallback SQL and tenant scope on the real v175 schema."""
    from api.irrigation_source_binding import aquifer_allocation_blocker

    admin = await _connect(ADMIN_URL)
    app = await _connect(APP_URL)
    try:
        await _assert_app_role_restricted(app)
        schema = await app.fetchrow(
            "SELECT c.relrowsecurity, c.relforcerowsecurity, a.attnotnull "
            "FROM pg_class c JOIN pg_attribute a ON a.attrelid=c.oid "
            "WHERE c.oid='canonical_irrigation_capability_graphs'::regclass "
            "AND a.attname='well_id'"
        )
        assert schema is not None and all(schema.values()), (
            "the real graph must retain FORCE RLS and its non-null well column"
        )
        tenant, other = str(uuid4()), str(uuid4())
        field, season = f"persisted-{uuid4()}", f"season-{uuid4()}"
        source = await _seed_source(admin, tenant, ec_limit=None)
        project = await admin.fetchval(
            "SELECT project_id FROM irrigation_water_sources WHERE id=$1", source
        )
        well, pump, machine, controller, energy = (uuid4() for _ in range(5))
        await admin.execute(
            "INSERT INTO irrigation_wells(id,tenant_id,water_source_id,name) "
            "VALUES($1,$2,$3,'h51-persisted')",
            well,
            tenant,
            source,
        )
        await admin.execute(
            "INSERT INTO irrigation_pumps(id,tenant_id,project_id,name,pump_type) "
            "VALUES($1,$2,$3,'h51-persisted','submersible')",
            pump,
            tenant,
            project,
        )
        await admin.execute(
            "INSERT INTO irrigation_machines(id,tenant_id,project_id,name,machine_type) "
            "VALUES($1,$2,$3,'h51-persisted','center_pivot')",
            machine,
            tenant,
            project,
        )
        await admin.execute(
            "INSERT INTO irrigation_controllers(id,tenant_id,project_id,name,provider) "
            "VALUES($1,$2,$3,'h51-persisted','synthetic')",
            controller,
            tenant,
            project,
        )
        await admin.execute(
            "INSERT INTO irrigation_energy_systems(id,tenant_id,project_id,name,system_type) "
            "VALUES($1,$2,$3,'h51-persisted','grid')",
            energy,
            tenant,
            project,
        )
        # The well exists only in the relational column, not in the historic JSON payload.
        await admin.execute(
            """INSERT INTO canonical_irrigation_capability_graphs
               (tenant_id,project_id,field_id,season_id,well_id,pump_id,machine_id,
                controller_id,energy_system_id,capability_id,status,operational_eligible,
                maximum_flow_lps,maximum_daily_depth_mm,maximum_safe_depth_mm_event,
                terminal_pressure_bar,capability_digest,payload)
               VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'verified',true,
                      30,20,10,2,$11,'{}'::jsonb)""",
            tenant,
            project,
            field,
            season,
            well,
            pump,
            machine,
            controller,
            energy,
            str(uuid4()),
            "a" * 64,
        )
        if binding_state == "expired":
            await _bind(admin, tenant, field, source, valid_from_days=2, valid_to_days=-1)
        now = datetime.now(UTC)
        await app.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)
        assert await resolve_active_bindings(app, field, now=now) == []

        async def reason(*, scope=tenant, requested_season=season):
            return await aquifer_allocation_blocker(
                app,
                field,
                tenant_id=scope,
                start=now,
                end=now + timedelta(days=3),
                season_id=requested_season,
            )

        assert await reason() == "AQUIFER_ALLOCATION_UNVERIFIED"
        assert await reason(requested_season=f"other-{season}") is None
        assert await reason(scope=other) == "water_source_binding_unresolved"
        await app.execute("SELECT set_config('app.current_tenant',$1,false)", other)
        # This separate read contains no tenant predicate, so the assertion exercises RLS.
        assert (
            await app.fetchval(
                "SELECT count(*) FROM canonical_irrigation_capability_graphs "
                "WHERE field_id=$1 AND season_id=$2",
                field,
                season,
            )
            == 0
        )
        assert await reason(scope=other) is None
        assert await reason() == "water_source_binding_unresolved"
    finally:
        await app.close()
        await admin.close()


@pytest.mark.asyncio
async def test_hourly_source_assignment_transition_boundaries_under_rls():
    from api.irrigation_source_binding import source_assignment_transition_blocker

    admin = await _connect(ADMIN_URL)
    app = await _connect(APP_URL)
    try:
        await _assert_app_role_restricted(app)
        tenant, other = str(uuid4()), str(uuid4())
        field = f"h51-window-{uuid4()}"
        now = datetime.now(UTC)
        end = now + timedelta(hours=24)
        reason = "water_source_assignment_changes_in_horizon"

        async def bind(scope, fid, start, stop, status="active"):
            source = await _seed_source(admin, scope, ec_limit=2.0)
            await admin.execute(
                """INSERT INTO field_irrigation_source_assignments
                   (tenant_id,field_id,water_source_id,valid_from,valid_to,status)
                   VALUES ($1,$2,$3,$4,$5,$6)""",
                scope,
                fid,
                source,
                start,
                stop,
                status,
            )

        async def check(fid=field, scope=tenant):
            return await source_assignment_transition_blocker(
                app, fid, tenant_id=scope, start=now, end=end
            )

        await app.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)
        # Exact endpoints are not interior transitions.
        await bind(tenant, field, now, end)
        await bind(tenant, field, end, None)
        await bind(tenant, field, now + timedelta(hours=3), None, "suspended")
        await bind(other, field, now + timedelta(hours=2), None)
        assert await check() is None
        assert await check(scope=other) == "water_source_binding_unresolved"
        await app.execute("SELECT set_config('app.current_tenant',$1,false)", other)
        assert await check(scope=other) == reason
        await app.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)

        future = f"h51-future-{uuid4()}"
        await bind(tenant, future, now + timedelta(minutes=30), None)
        assert await check(future) == reason
        expiry = f"h51-expiry-{uuid4()}"
        await bind(tenant, expiry, now - timedelta(days=1), now + timedelta(minutes=30))
        assert await check(expiry) == reason
        assert await check(f"h51-unbound-{uuid4()}") is None
    finally:
        await app.close()
        await admin.close()
