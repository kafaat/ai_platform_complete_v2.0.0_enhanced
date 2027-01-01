"""Ground-verification reservation on the PostgreSQL anomaly store (live PG, v191 table).

SCOUTING-ANOMALY-VERIFY-RACE-ORPHAN-TASK-01: the verification route used to create the
field-management scouting task *before* the versioned anomaly transition, so a resolve racing
the dispatch could leave a pending task no anomaly pointed at. The route now reserves the
verification against the expected version first (``reserve_verification``), dispatches, then
attaches the task (``attach_verification_task``) or gives the reservation back
(``release_verification_reservation``). This file proves the PostgreSQL store's half of that on a
real database, as the NOBYPASSRLS application role, under FORCE RLS: a racing resolve is refused
while the reservation is pending, concurrent reservations have one winner, a release restores the
prior state, and the operations stay tenant-bound.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration]

_CERTIFICATION_REQUIRED = os.getenv("ANOMALY_RESERVATION_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")

_SERVICE_DIR = Path(__file__).resolve().parents[1] / "services" / "vegetation-analysis-service"
DSN = os.getenv("TEST_DATABASE_URL", "")
KEY = "r" * 64


async def _probe() -> str:
    if not DSN:
        return "TEST_DATABASE_URL is not set"
    try:
        conn = await asyncpg.connect(DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        if await conn.fetchval("SELECT to_regclass('public.signal_anomalies')") is None:
            return "schema not migrated (signal_anomalies missing)"
        if await conn.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
        ):
            return "TEST_DATABASE_URL bypasses RLS; the store must be measured as the app role"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())
if _WHY and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        f"ANOMALY_RESERVATION_CERTIFICATION_REQUIRED=1 but the live database is unusable: {_WHY}"
    )
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))


def _store_module():
    service_dir = str(_SERVICE_DIR)
    while service_dir in sys.path:
        sys.path.remove(service_dir)
    sys.path.insert(0, service_dir)
    import anomaly_store
    import anomaly_store_pg

    return anomaly_store, anomaly_store_pg


async def _seeded(tenant: str | None = None):
    anomaly_store, anomaly_store_pg = _store_module()
    store = anomaly_store_pg.PostgresAnomalyStore(DSN)
    tenant = tenant or str(uuid.uuid4())
    ref = f"urn:sahool:anomaly:resv_{uuid.uuid4().hex[:16]}"
    created = await store.upsert_detected(
        {
            "anomaly_ref": ref,
            "tenant_id": tenant,
            "field_id": "fld_resv",
            "season_id": "sea_resv",
            "signal_type": "ndvi_decline",
            "severity": "high",
        }
    )
    assert created["aggregate_version"] == 1, created
    return anomaly_store, store, tenant, ref


@pytest.mark.asyncio
async def test_a_resolve_racing_the_dispatch_is_refused_and_the_task_attaches():
    anomaly_store, store, tenant, ref = await _seeded()
    try:
        asked_by = {"severity": "critical", "reason_codes": ["baseline:same_phenological_stage"]}
        reserved = await store.reserve_verification(
            ref, expected_version=1, idempotency_key=KEY, tenant_id=tenant, evaluation=asked_by
        )
        assert reserved["status"] == "verification_requested", reserved
        # A retry reads the terms of the visit back from here, not from the first detection.
        kept = (await store.get(ref, tenant_id=tenant))["payload"]
        assert kept["verification_reservation"]["evaluation"] == asked_by, kept
        assert kept["severity"] == "high", kept
        assert reserved["task_ref"] is None, "no task exists while the dispatch runs"
        assert reserved["payload"]["verification_reservation"]["state"] == "pending", reserved
        # The dispatch is in flight: resolves with the old and with the current version, and a
        # verification result, all race it concurrently. Every one must be refused.
        racers = await asyncio.gather(
            store.transition(ref, "resolved", expected_version=1, tenant_id=tenant),
            store.transition(ref, "resolved", expected_version=2, tenant_id=tenant),
            store.transition(ref, "rejected", expected_version=2, tenant_id=tenant),
            return_exceptions=True,
        )
        reasons = sorted(str(r) for r in racers)
        assert all(isinstance(r, anomaly_store.InvalidTransition) for r in racers), racers
        assert reasons == [
            "aggregate_version_conflict",
            "verification_reservation_pending",
            "verification_reservation_pending",
        ], reasons
        attached = await store.attach_verification_task(
            ref,
            expected_version=2,
            idempotency_key=KEY,
            task_ref="urn:sahool:task:t-live",
            tenant_id=tenant,
        )
        assert attached["task_ref"] == "urn:sahool:task:t-live", attached
        assert attached["payload"]["verification_reservation"]["state"] == "attached", attached
        confirmed = await store.transition(ref, "confirmed", expected_version=3, tenant_id=tenant)
        assert confirmed["status"] == "confirmed", "the lifecycle resumes after the attach"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_concurrent_reservations_have_one_winner():
    anomaly_store, store, tenant, ref = await _seeded()
    try:
        results = await asyncio.gather(
            *(
                store.reserve_verification(
                    ref, expected_version=1, idempotency_key=KEY, tenant_id=tenant
                )
                for _ in range(5)
            ),
            return_exceptions=True,
        )
        winners = [r for r in results if isinstance(r, dict)]
        losers = [str(r) for r in results if isinstance(r, anomaly_store.InvalidTransition)]
        assert len(winners) == 1, results
        assert losers == ["aggregate_version_conflict"] * 4, results
        current = await store.get(ref, tenant_id=tenant)
        assert current["aggregate_version"] == 2, "exactly one reservation was written"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_a_release_restores_the_prior_state():
    anomaly_store, store, tenant, ref = await _seeded()
    try:
        await store.transition(ref, "triaged", expected_version=1, tenant_id=tenant)
        asked_by = {"severity": "critical"}
        await store.reserve_verification(
            ref, expected_version=2, idempotency_key=KEY, tenant_id=tenant, evaluation=asked_by
        )
        released = await store.release_verification_reservation(
            ref,
            expected_version=3,
            idempotency_key=KEY,
            reason="task_service_rejected:422",
            tenant_id=tenant,
        )
        assert released["status"] == "triaged", released
        assert released["task_ref"] is None, released
        assert "verification_reservation" not in released["payload"], released["payload"]
        # The next reservation, one that names no evaluation, still knows why it was asked for.
        again = await store.reserve_verification(
            ref, expected_version=4, idempotency_key=KEY, tenant_id=tenant
        )
        assert again["payload"]["verification_reservation"]["evaluation"] == asked_by, again
        assert "verification_reservation_released" not in again["payload"], again["payload"]
        await store.release_verification_reservation(
            ref, expected_version=5, idempotency_key=KEY, reason="x", tenant_id=tenant
        )
        resolved = await store.transition(ref, "resolved", expected_version=6, tenant_id=tenant)
        assert resolved["status"] == "resolved", "a released anomaly is open again"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_a_request_without_an_evaluation_reserves_the_newest_and_an_overdue_one_is_dated_again():
    anomaly_store, store, tenant, ref = await _seeded()
    now = datetime.now(UTC)
    asked_by = {
        "detection_run_ref": "urn:sahool:processing-run:newest",
        "severity": "critical",
        "verification_deadline": (now - timedelta(hours=1)).isoformat(),
        "reason_codes": ["direction:decline"],
        "detected_at": (now - timedelta(hours=25)).isoformat(),
    }
    older = {**asked_by, "severity": "low", "detected_at": (now - timedelta(days=3)).isoformat()}
    try:
        with pytest.raises(anomaly_store.AnomalyNotFound):
            await store.record_evaluation(ref, evaluation=older, tenant_id=str(uuid.uuid4()))
        # Concurrent detections: whichever is written last, the newest is the one that stays.
        await asyncio.gather(
            *(
                store.record_evaluation(ref, evaluation=item, tenant_id=tenant)
                for item in (older, asked_by, older)
            )
        )
        kept = await store.get(ref, tenant_id=tenant)
        assert kept["aggregate_version"] == 1, "not a lifecycle change"
        assert kept["payload"]["latest_evaluation"] == asked_by, kept
        assert kept["payload"]["severity"] == "high", "the first detection is not rewritten"

        reserved = await store.reserve_verification(
            ref, expected_version=1, idempotency_key=KEY, tenant_id=tenant
        )
        evaluation = reserved["payload"]["verification_reservation"]["evaluation"]
        assert evaluation["severity"] == "critical", evaluation
        due = datetime.fromisoformat(evaluation["verification_deadline"])
        assert timedelta(hours=23) < due - now < timedelta(hours=25), evaluation
        assert evaluation["visit_overdue_since"] == asked_by["verification_deadline"], evaluation
        # The visit is asked for: a later detection leaves its terms and its record alone.
        assert await store.record_evaluation(ref, evaluation=older, tenant_id=tenant) == reserved

        with pytest.raises(anomaly_store.InvalidTransition, match="key_mismatch"):
            await store.renew_verification_deadline(
                ref, expected_version=2, idempotency_key="x" * 64, tenant_id=tenant
            )
        # Two resumed requests: one dates it, the other must read what was written.
        renewed = await asyncio.gather(
            *(
                store.renew_verification_deadline(
                    ref, expected_version=2, idempotency_key=KEY, tenant_id=tenant
                )
                for _ in range(2)
            ),
            return_exceptions=True,
        )
        assert sorted(type(item).__name__ for item in renewed) == ["InvalidTransition", "dict"]
        current = await store.get(ref, tenant_id=tenant)
        assert current["aggregate_version"] == 3, current
        assert current["payload"]["verification_reservation"]["state"] == "pending", current

        # A pending visit takes a worse evaluation, brought or stored, and never a milder one.
        _, second, other, ref = await _seeded()
        try:
            await second.reserve_verification(
                ref, expected_version=1, idempotency_key=KEY, tenant_id=other, evaluation=older
            )
            await second.record_evaluation(
                ref, evaluation={**asked_by, "severity": "medium"}, tenant_id=other
            )
            for version, brought, stands in (
                (2, None, "medium"),
                (3, asked_by, "critical"),
                (4, older, "critical"),
            ):
                row = await second.renew_verification_deadline(
                    ref,
                    expected_version=version,
                    idempotency_key=KEY,
                    tenant_id=other,
                    evaluation=brought,
                )
                evaluation = row["payload"]["verification_reservation"]["evaluation"]
                assert evaluation["severity"] == stands, evaluation
        finally:
            await second.close()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_another_tenant_cannot_reserve_attach_or_release():
    anomaly_store, store, tenant, ref = await _seeded()
    other = str(uuid.uuid4())
    try:
        with pytest.raises(anomaly_store.AnomalyNotFound):
            await store.reserve_verification(
                ref, expected_version=1, idempotency_key=KEY, tenant_id=other
            )
        await store.reserve_verification(
            ref, expected_version=1, idempotency_key=KEY, tenant_id=tenant
        )
        with pytest.raises(anomaly_store.AnomalyNotFound):
            await store.attach_verification_task(
                ref,
                expected_version=2,
                idempotency_key=KEY,
                task_ref="urn:sahool:task:t-x",
                tenant_id=other,
            )
        with pytest.raises(anomaly_store.AnomalyNotFound):
            await store.release_verification_reservation(
                ref, expected_version=2, idempotency_key=KEY, reason="x", tenant_id=other
            )
        current = await store.get(ref, tenant_id=tenant)
        assert current["payload"]["verification_reservation"]["state"] == "pending", current
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_referral_claim_is_exclusive_across_pg_pools_and_tenants():
    errors, backend, tenant, ref = await _seeded()
    from anomaly_runtime import AnomalyStoreFacade
    from anomaly_store_pg import PostgresAnomalyStore

    first = AnomalyStoreFacade(backend)
    second = AnomalyStoreFacade(PostgresAnomalyStore(DSN))
    diagnosis = {"diagnosis_ref": "urn:sahool:diagnosis:test"}
    context = {"field_state_ref": "urn:sahool:field-state:1"}

    async def claim(store, version=4, who=tenant, refs=None):
        return await store.reserve_referral(
            ref,
            expected_version=version,
            tenant_id=who,
            diagnosis=diagnosis,
            context=refs or context,
        )

    try:
        for version, state in enumerate(
            ("verification_requested", "confirmed", "diagnosis_proposed"), 1
        ):
            await first.transition(
                ref,
                state,
                expected_version=version,
                tenant_id=tenant,
                patch={"diagnosis": diagnosis} if version == 3 else None,
            )
        with pytest.raises(errors.AnomalyNotFound):
            await claim(second, who=str(uuid.uuid4()))
        with pytest.raises(errors.InvalidTransition, match="aggregate_version_conflict"):
            await claim(first, 3)
        results = await asyncio.gather(claim(first), claim(second), return_exceptions=True)
        assert sum(isinstance(r, errors.InvalidTransition) for r in results) == 1
        assert [r["aggregate_version"] for r in results if isinstance(r, dict)] == [5]
        with pytest.raises(errors.InvalidTransition, match="referral_reservation_pending"):
            await claim(second, 5)
        with pytest.raises(errors.InvalidTransition, match="referral_reservation_pending"):
            await second.transition(ref, "resolved", expected_version=5, tenant_id=tenant)
        await first.finish_referral(ref, reserved_version=5, tenant_id=tenant, result=None)
        with pytest.raises(errors.InvalidTransition, match="context_changed"):
            await claim(second, 6, refs={"field_state_ref": "urn:sahool:field-state:2"})
        await claim(second, 6)
        with pytest.raises(errors.InvalidTransition, match="aggregate_version_conflict"):
            await first.finish_referral(ref, reserved_version=5, tenant_id=tenant, result=None)
        done = await second.finish_referral(
            ref,
            reserved_version=7,
            tenant_id=tenant,
            result={"referral": {"ref": "test"}, "decision_service": {"stage": "candidate"}},
        )
        assert done["status"] == "decision_referred"
        assert "referral_pending" not in done["payload"]
    finally:
        await asyncio.gather(first.close(), second.close())
