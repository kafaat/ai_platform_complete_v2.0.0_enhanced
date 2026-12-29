"""The commissioning owner read and the authorization hand-off, on live PostgreSQL.

#1758 made automation re-read the current persisted certificate instead of trusting the one in
the request. This drives the real routes in `api/routers/irrigation_engineering.py`: certificates
are written by `issue_commissioning_certificate` itself, read back by
`get_current_commissioning_certificate`, and compared by `evaluate_execution_authorization`. The
app pool is a real asyncpg pool on the restricted NOBYPASSRLS role (`TEST_DATABASE_URL`) and
`tenant_connection` is not replaced, so another tenant's rows are hidden by RLS, not by the
test. Only the execution kernel (`authorize_execution`, tested in
`services/sahool-platform/tests/test_irrigation_commissioning_runtime.py`) is replaced by a
recorder, so each case sees exactly which certificate reached it.

Replaces the SQLite stand-in carried in #1757/#1758 (owner decision on carrier C3, 2026-12-07:
no new fake connections). COMMISSIONING_OWNER_CERTIFICATION_REQUIRED=1 turns a missing database
into a failure instead of a skip.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = [pytest.mark.integration]

_REQUIRED = os.getenv("COMMISSIONING_OWNER_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
    from fastapi import HTTPException
except ImportError:
    if _REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")
    pytest.importorskip("fastapi")
    from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
DSN = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", DSN)
DIGEST = "a" * 64
REQUIRED_TESTS = [
    "pump_curve",
    "operating_pressure",
    "actual_flow",
    "pressure_stability",
    "leak_and_pressure_collapse",
    "dry_run_protection",
    "voltage_drop",
    "frequency_stability",
    "essential_sensors",
    "emergency_stop",
    "controller_connectivity",
    "valve_state",
]


async def _probe() -> str:
    if not DSN:
        return "TEST_DATABASE_URL missing"
    try:
        admin = await asyncpg.connect(ADMIN_DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        has = await admin.fetchval("SELECT to_regclass('irrigation_commissioning_certificates_v2')")
        return "" if has else "irrigation_commissioning_certificates_v2 not present"
    finally:
        await admin.close()


@pytest.fixture(scope="module", autouse=True)
def require_live_database():
    # Probe only when pytest runs these integration cases, after marker selection.
    reason = asyncio.run(_probe())
    if reason:
        if _REQUIRED:
            pytest.fail(f"COMMISSIONING_OWNER_CERTIFICATION_REQUIRED=1 but {reason}")
        pytest.skip(reason)


@pytest.fixture
def live(monkeypatch):
    """Fresh tenants and system per test; the routes run on a real pool."""
    monkeypatch.syspath_prepend(str(PLATFORM))
    from api import platform_runtime
    from api.irrigation_commissioning_runtime import (
        CommissioningCertificateInput,
        CommissioningTest,
        CommissioningTestOutcome,
        build_commissioning_certificate,
    )
    from api.routers import irrigation_engineering as engineering

    handed = []

    def kernel(**kw):
        handed.append(kw["certificate"])
        return kw["certificate"]

    monkeypatch.setattr(engineering, "authorize_execution", kernel)
    tenant_a, tenant_b = str(uuid.uuid4()), str(uuid.uuid4())
    system_id = f"sys-{uuid.uuid4().hex[:10]}"

    def user(tenant):
        return SimpleNamespace(tenant_id=tenant, user_id=uuid.uuid4(), role="owner")

    def payload(version, *, tenant=tenant_a, fail=None, expired=False):
        tested = datetime(2026, 7, 14, tzinfo=UTC)
        valid_until = tested + timedelta(days=3650)
        if expired:
            tested = datetime(2000, 1, 1, tzinfo=UTC)
            valid_until = tested + timedelta(days=1)
        tests = [
            CommissioningTest(
                test_id=f"t{i}",
                test_type=kind,
                outcome=(
                    CommissioningTestOutcome.FAIL if kind == fail else CommissioningTestOutcome.PASS
                ),
                tested_at=tested,
                measured={"value": 1.0},
                design={"value": 1.0},
                evidence_digests=[DIGEST],
            )
            for i, kind in enumerate(REQUIRED_TESTS)
        ]
        return CommissioningCertificateInput(
            certificate_id=f"cert-{uuid.uuid4().hex[:12]}",
            tenant_id=tenant,
            field_id=f"fld_{uuid.uuid4().hex[:12]}",
            season_id=None,
            system_id=system_id,
            machine_id="machine-1",
            pump_id="pump-1",
            controller_id="controller-1",  # automation without a controller is FAIL
            specification_version="1",
            specification_digest=DIGEST,
            capability_graph_digest="b" * 64,
            commissioning_version=version,
            tested_at=tested,
            valid_until=valid_until,
            tests=tests,
            safety_interlocks={
                "emergency_stop": True,
                "dry_run_protection": True,
                "overpressure_protection": True,
                "loss_of_communication_safe_state": True,
                "manual_override": True,
            },
            execution_limits={"max_flow_lps": 80},
            requested_execution_modes=["supervised", "automated"],
            issued_by=str(uuid.uuid4()),
            reviewed_by=str(uuid.uuid4()),
        )

    async def run(steps):
        pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2)
        try:
            monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
            role = await pool.fetchrow(
                "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
            )
            assert not role["rolsuper"] and not role["rolbypassrls"], "needs the app role"
            return await steps()
        finally:
            await pool.close()

    async def issue(version, **kw):
        tenant = kw.get("tenant", tenant_a)
        cert = await engineering.issue_commissioning_certificate(
            payload(version, **kw), user(tenant)
        )
        expected = "fail" if kw.get("fail") or kw.get("expired") else "pass"
        assert cert.status.value == expected, cert.blocking_failures
        return cert

    async def revoke(cert):
        admin = await asyncpg.connect(ADMIN_DSN)
        try:
            await admin.execute(
                "UPDATE irrigation_commissioning_certificates_v2 SET status = 'revoked' "
                "WHERE certificate_id = $1",
                cert.certificate_id,
            )
        finally:
            await admin.close()

    async def statuses():
        admin = await asyncpg.connect(ADMIN_DSN)
        try:
            rows = await admin.fetch(
                "SELECT commissioning_version, status FROM irrigation_commissioning_certificates_v2 "
                "WHERE system_id = $1",
                system_id,
            )
        finally:
            await admin.close()
        return {r["commissioning_version"]: r["status"] for r in rows}

    async def current():
        return await engineering.get_current_commissioning_certificate(system_id, user(tenant_a))

    async def authorize(cert, mode="automated"):
        req = SimpleNamespace(
            requested_mode=mode,
            certificate=cert,
            decision_approved=True,
            telemetry_fresh=True,
            blocking_alarm=False,
            execution_window_valid=True,
            adapter_capable=True,
        )
        return await engineering.evaluate_execution_authorization(req, user(tenant_a))

    yield SimpleNamespace(
        run=run,
        issue=issue,
        revoke=revoke,
        statuses=statuses,
        current=current,
        authorize=authorize,
        handed=handed,
        payload=payload,
        build=build_commissioning_certificate,
        tenant_b=tenant_b,
    )

    async def cleanup():
        admin = await asyncpg.connect(ADMIN_DSN)
        try:
            await admin.execute(
                "DELETE FROM irrigation_commissioning_certificates_v2 WHERE system_id = $1",
                system_id,
            )
        finally:
            await admin.close()

    asyncio.run(cleanup())


@pytest.mark.parametrize("latest", ["fail", "revoked", "expired"])
def test_current_does_not_fall_back_to_old_pass(live, latest):
    async def steps():
        await live.issue(1)
        if latest == "fail":
            await live.issue(2, fail="pump_curve")
        elif latest == "expired":
            await live.issue(2, expired=True)
        else:
            # uq_irrigation_commissioning_one_current allows one pass/degraded row per system,
            # so the revoked v2 is written as fail and then revoked; v1 stays pass.
            await live.revoke(await live.issue(2, fail="pump_curve"))
        with pytest.raises(HTTPException) as exc:
            await live.current()
        return exc.value.status_code

    assert asyncio.run(live.run(steps)) == 404


def test_current_ignores_other_tenant(live):
    async def steps():
        cert = await live.issue(1)
        await live.issue(2, tenant=live.tenant_b, fail="pump_curve")
        return cert, await live.current()

    cert, current = asyncio.run(live.run(steps))
    assert current == cert


def test_automation_uses_only_current_owner_snapshot(live):
    async def steps():
        cert = await live.issue(1)
        return cert, await live.authorize(cert)

    cert, handed = asyncio.run(live.run(steps))
    assert handed == cert
    assert live.handed == [cert]


def test_unpersisted_certificate_is_not_authorized(live):
    async def steps():
        await live.issue(1)
        forged = live.build(live.payload(1))
        return await live.authorize(forged)

    assert asyncio.run(live.run(steps)) is None


def test_tampered_snapshot_is_not_authorized(live):
    async def steps():
        cert = await live.issue(1)
        return await live.authorize(cert.model_copy(update={"status": "degraded"}))

    assert asyncio.run(live.run(steps)) is None


def test_old_snapshot_is_not_authorized_after_failure(live):
    async def steps():
        cert = await live.issue(1)
        await live.issue(2, fail="pump_curve")
        return await live.authorize(cert, "supervised")

    assert asyncio.run(live.run(steps)) is None


def test_foreign_tenant_is_rejected_before_owner_read(live):
    async def steps():
        cert = await live.issue(1, tenant=live.tenant_b)
        with pytest.raises(HTTPException) as exc:
            await live.authorize(cert)
        return exc.value.status_code

    assert asyncio.run(live.run(steps)) == 403
    assert live.handed == []


def test_manual_without_certificate_needs_no_owner_read(live):
    async def steps():
        return await live.authorize(None, "manual_measured")

    assert asyncio.run(live.run(steps)) is None
    assert live.handed == [None]


def test_a_repaired_system_is_certified_again_after_a_failed_retest(live):
    """Pass, fail, then pass after repair (Devin on #1782): v186 allows one pass/degraded row per
    system, so issuing v3 used to conflict with the stale v1 pass (409) and automation could never
    return. Issuance now retires the older operational row, and v3 is the current certificate."""

    async def steps():
        first = await live.issue(1)
        await live.issue(2, fail="pump_curve")
        third = await live.issue(3)
        current = await live.current()
        handed = await live.authorize(third)
        stale = await live.authorize(first)
        statuses = await live.statuses()
        return third, current, handed, stale, statuses

    third, current, handed, stale, statuses = asyncio.run(live.run(steps))
    assert current == third
    assert handed == third
    assert stale is None
    assert statuses == {1: "superseded", 2: "fail", 3: "pass"}


def test_an_older_pass_still_conflicts_with_a_newer_one(live):
    async def steps():
        await live.issue(2)
        with pytest.raises(HTTPException) as exc:
            await live.issue(1)
        return exc.value.status_code, await live.statuses()

    code, statuses = asyncio.run(live.run(steps))
    assert code == 409
    assert statuses == {2: "pass"}


def test_an_owner_read_failure_other_than_404_is_not_read_as_no_certificate(live, monkeypatch):
    """Only 404 (no valid certificate) means "not current". Any other failure of the owner read
    must reach the caller, not be swallowed into an unauthorized-but-successful answer, and the
    kernel must not run (hospital note on #1782)."""
    from api.routers import irrigation_engineering as engineering

    async def broken(system_id, user):
        raise HTTPException(status_code=503, detail="owner read unavailable")

    async def steps():
        cert = await live.issue(1)
        monkeypatch.setattr(engineering, "get_current_commissioning_certificate", broken)
        with pytest.raises(HTTPException) as exc:
            await live.authorize(cert)
        return exc.value.status_code

    assert asyncio.run(live.run(steps)) == 503
    assert live.handed == []


def test_d04_calculation_and_positive_eligibility_do_not_issue_or_dispatch(live, monkeypatch):
    import httpx
    from api import irrigation_commissioning_runtime as runtime
    from api import platform_runtime
    from api.routers import irrigation_engineering as engineering
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI

    # Exercise the real kernel, unlike the fixture's owner-routing spy.
    monkeypatch.setattr(engineering, "authorize_execution", runtime.authorize_execution)
    seed = live.payload(1)
    owner = UserSchema(str(uuid.uuid4()), str(seed.tenant_id), UserRole("owner"), "design")
    app = FastAPI()
    app.include_router(engineering.router)
    app.dependency_overrides[platform_runtime.get_current_user] = lambda: owner
    root = "/api/v1/irrigation/engineering"
    calculation = dict(
        specification=dict(
            tenant_id=str(seed.tenant_id),
            field_id=seed.field_id,
            system_id=seed.system_id,
            system_type="drip",
            name="Test system",
            irrigated_area_ha=1,
            design_flow_lps=8,
        ),
        water_demand=dict(net_depth_mm=6),
    )

    async def steps():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:
            before = await client.post(root + "/calculate", json=calculation)
            assert before.status_code == 200, before.text
            assert before.json()["result_kind"] == "design_preview"
            assert before.json()["persisted"] is before.json()["dispatch_authorized"] is False
            assert not await live.statuses()
            current = root + "/commissioning/systems/" + seed.system_id + "/current"
            assert (await client.get(current)).status_code == 404
            saved = await client.post(
                root + "/commissioning/certificates", json=seed.model_dump(mode="json")
            )
            assert saved.status_code == 200, saved.text
            cert = saved.json()
            assert (
                await client.post(root + "/calculate", json=calculation)
            ).json() == before.json()
            assert (await client.get(current)).json() == cert
            scenario = dict(
                requested_mode="automated",
                certificate=cert,
                decision_approved=True,
                telemetry_fresh=True,
                blocking_alarm=False,
                adapter_capable=True,
                execution_window_valid=True,
            )
            evaluation = await client.post(root + "/commissioning/authorize", json=scenario)
            assert evaluation.status_code == 200, evaluation.text
            result = evaluation.json()
            assert result["execution_allowed"] and result["result_kind"] == "eligibility_preview"
            assert result["dispatch_authorized"] is result["persisted"] is False
            assert (
                not {"authorization_id", "execution_request_id", "dispatch_authorization_id"}
                & result.keys()
            )
            assert await live.statuses() == {1: "pass"}
            await live.issue(2)
            stale = await client.post(root + "/commissioning/authorize", json=scenario)
            assert not stale.json()["execution_allowed"]
            assert (await client.get(current)).json()["commissioning_version"] == 2
            admin = await asyncpg.connect(ADMIN_DSN)
            try:
                for table in (
                    "irrigation_engineering_calculations",
                    "irrigation_execution_authorizations_v2",
                ):
                    assert not await admin.fetchval(
                        f"SELECT EXISTS (SELECT FROM {table} WHERE tenant_id=$1)", seed.tenant_id
                    )
            finally:
                await admin.close()

    asyncio.run(live.run(steps))


def test_d04_unknown_mode_is_not_a_certificateless_pass(live, monkeypatch):
    from api import irrigation_commissioning_runtime as runtime
    from api.routers import irrigation_engineering as engineering

    monkeypatch.setattr(engineering, "authorize_execution", runtime.authorize_execution)

    async def steps():
        output = await live.authorize(None, mode="unexpected")
        assert output.blocking_reasons == ["UNSUPPORTED_EXECUTION_MODE"]
        assert not output.execution_allowed and not output.dispatch_authorized

    asyncio.run(live.run(steps))
