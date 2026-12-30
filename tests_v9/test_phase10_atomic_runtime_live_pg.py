"""Phase 10 runtime writes are typed, tenant-scoped and locally atomic on real PG.

The full platform app and its service/JWT guards run through ASGI. The actual
database pool is initialized under a fresh NOSUPERUSER/NOBYPASSRLS login role on
the unmodified full migration schema. A tenant-scoped PostgreSQL trigger raises
at the last cycle write to test rollback, including rows written much earlier.

Only the decision-service network boundary is replaced when explicitly testing
its acknowledgement/mirror contract. That cannot prove distributed atomicity.
No production service, model artifact, equipment or image provider is invoked.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

_REQUIRED = os.getenv("PHASE10_ATOMIC_CERTIFICATION_REQUIRED") == "1"
try:
    import asyncpg
    import httpx
except ImportError:
    if _REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")
    httpx = pytest.importorskip("httpx")

ROOT = Path(os.getenv("PHASE_RUNTIME_TEST_SOURCE_ROOT", str(Path(__file__).resolve().parents[1])))
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", "")
if not ADMIN_DSN and _REQUIRED:
    raise RuntimeError("PHASE10_ATOMIC_CERTIFICATION_REQUIRED=1 requires TEST_DATABASE_ADMIN_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not ADMIN_DSN, reason="needs migrated PostgreSQL admin DSN"),
]

CYCLE = "/v1/phase10/learning/cycle"
DATASET = "/v1/phase10/learning/dataset"
CYCLE_TABLES = (
    "model_lifecycle_decisions",
    "online_learning_updates",
    "scenario_runs",
    "feature_set_versions_runtime",
    "feature_definitions_runtime",
    "offline_dataset_versions_runtime",
    "point_in_time_snapshots_runtime",
    "model_versions_runtime",
    "model_promotion_history_runtime",
    "model_serving_aliases_runtime",
    "model_rollback_history_runtime",
)
DATASET_TABLES = ("feature_set_specs", "training_datasets", "online_feature_values")
TOKEN = "phase10-local-service-token"


def proof(name, **result):
    """Optional audit artifact; ordinary CI needs only pytest's assertions."""
    if destination := os.getenv("PHASE10_PROOF_DIR"):
        path = Path(destination)
        path.mkdir(parents=True, exist_ok=True)
        (path / (name + ".json")).write_text(
            json.dumps(result, indent=2, default=str), encoding="utf-8"
        )


def records(tenant):
    return [
        {
            "feature_id": f"phase10-feature-{i}",
            "entity_type": "field",
            "entity_id": "phase10-field",
            "tenant_id": str(tenant),
            "source_version": "phase10-source-v1",
            "event_time": f"2026-06-26T{i:02d}:00:00+03:00",
            "available_at": f"2026-06-26T{i:02d}:01:00+03:00",
            "ingested_at": f"2026-06-26T{i:02d}:02:00+03:00",
            "prediction_at": f"2026-06-26T{i:02d}:03:00+03:00",
            "features": {"ndvi": 0.5, "etc_mm": 5 + i},
            "labels": {"net_benefit": 10 + i},
        }
        for i in range(12)
    ]


def cycle_body(tenant, field, *, models=False):
    body = {
        "phase9_cycle": {
            "cycle_id": "phase10-replay-cycle",
            "feature_store_batch": records(tenant),
            "canonical_runtime": {
                "canonical_state": {
                    "field_id": str(field),
                    "state": {"state_id": "phase10-state", "operational_truths": {"yield_t_ha": 4}},
                }
            },
        }
    }
    if models:
        body.update(
            champion_model={
                "model_id": "phase10-champion",
                "name": "phase10-yield",
                "version": "v1",
                "task": "agronomic_recommendation",
                "metrics": {"score": 0.5},
                "artifacts": {"uri": "minio://fixture/champion"},
            },
            challenger_model={
                "model_id": "phase10-challenger",
                "name": "phase10-yield",
                "version": "v2",
                "task": "agronomic_recommendation",
                "metrics": {"score": 0.9},
                "artifacts": {"uri": "minio://fixture/challenger"},
            },
            scenario={"rainfall_delta_pct": -20, "baseline_yield_t_ha": 4},
        )
    return body


class Live:
    def __init__(self, monkeypatch):
        self.mp = monkeypatch
        self.tenant, self.other = uuid.uuid4(), uuid.uuid4()
        self.field = uuid.uuid4()
        self.role = "phase10_app_" + uuid.uuid4().hex[:10]
        self.trigger = "phase10_late_" + uuid.uuid4().hex[:10]
        self.exceptions = []

    async def __aenter__(self):
        self.admin = await asyncpg.connect(ADMIN_DSN, statement_cache_size=0)
        required = CYCLE_TABLES + DATASET_TABLES + ("field_feature_store_candidate", "fields")
        for table in required:
            assert await self.admin.fetchval("SELECT to_regclass($1)", table), (
                f"full MANIFEST missing {table}"
            )
        await self.admin.execute(
            f"CREATE ROLE \"{self.role}\" LOGIN PASSWORD 'local_phase10_only' NOSUPERUSER NOBYPASSRLS NOINHERIT;"
            f'GRANT USAGE ON SCHEMA public TO "{self.role}";'
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{self.role}";'
            f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{self.role}";'
            f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO "{self.role}";'
        )
        # Match platform deployment. No direct table DML on Agriai products.
        await self.admin.execute(
            f'GRANT sahool_r27_call_platform TO "{self.role}";'
            f'REVOKE EXECUTE ON FUNCTION public.agriai_record_learning(uuid,text,jsonb) FROM "{self.role}";'
            "REVOKE INSERT, UPDATE, DELETE ON feature_set_specs, training_datasets, "
            "model_lifecycle_decisions, scenario_runs, feature_set_versions_runtime, "
            f'model_versions_runtime FROM "{self.role}";'
        )
        parts = urlsplit(ADMIN_DSN)
        app_dsn = urlunsplit(
            parts._replace(
                netloc=f"{self.role}:local_phase10_only@{parts.hostname}:{parts.port or 5432}"
            )
        )
        for key, value in {
            "DATABASE_URL": app_dsn,
            "JOBS_DATABASE_URL": app_dsn,
            "DB_POOL_MIN": "1",
            "DB_POOL_MAX": "2",
            "SAHOOL_ENV": "test",
            "JWT_SECRET": "phase10-local-jwt-signing-secret-over-32-characters",
            "JWT_PUBLIC_KEY": "",
            "JWT_PRIVATE_KEY": "",
            "SAHOOL_AGENT_TOKEN": TOKEN,
            "PHASE_RUNTIME_PERSISTENCE_REQUIRED": "1",
            "SAHOOL_DECISION_WRITE_MODE": "platform_sor",
            "DECISION_SERVICE_SOR_ENABLED": "false",
            "DECISION_SERVICE_URL": "",
            "SAHOOL_FARM_SCOPE_ENFORCE": "0",
            "SAHOOL_RATE_LIMIT_PER_MIN": "1000",
            "OTEL_SDK_DISABLED": "true",
            "NATS_URL": "",
        }.items():
            self.mp.setenv(key, value)
        self.mp.syspath_prepend(str(ROOT))
        self.mp.syspath_prepend(str(ROOT / "services/sahool-platform"))
        from api import main, phase_runtime_store, platform_runtime
        from core.canonical_schemas import UserRole, UserSchema

        assert Path(main.__file__).resolve().is_relative_to(ROOT.resolve())
        self.main, self.store, self.rt = main, phase_runtime_store, platform_runtime
        self.UserSchema, self.UserRole = UserSchema, UserRole
        assert not main.app.dependency_overrides, "real guards, no dependency overrides"
        await main._init_db_pool()
        self.pool = main.app.state.db_pool
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            role = await conn.fetchrow(
                "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user"
            )
            assert role["current_user"] == self.role
            assert not role["rolsuper"] and not role["rolbypassrls"]
        await self.admin.execute(
            "INSERT INTO fields(field_id,name,tenant_id) VALUES($1,$1,$2)",
            str(self.field),
            self.tenant,
        )

        async def observed_app(scope, receive, send):
            try:
                await main.app(scope, receive, send)
            except Exception as exc:
                self.exceptions.append({"type": type(exc).__name__, "message": str(exc)})
                raise

        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=observed_app, raise_app_exceptions=False),
            base_url="http://phase10.local",
            headers=self.headers(self.tenant),
        )
        return self

    async def __aexit__(self, *exc):
        try:
            await self.client.aclose()
            await self.main._close_db_pool()
        finally:
            await self.remove_late_failure()
            await self.admin.execute(f'DROP OWNED BY "{self.role}"; DROP ROLE "{self.role}"')
            await self.admin.close()

    def headers(self, tenant):
        user = self.UserSchema(
            user_id="phase10-local-owner",
            tenant_id=str(tenant),
            role=self.UserRole.OWNER,
            name_ar="",
        )
        return {
            "Authorization": "Bearer " + self.rt.create_token(user),
            "X-Agent-Token": TOKEN,
            "X-Tenant-Id": str(tenant),
        }

    async def counts(self, tenant=None, tables=CYCLE_TABLES):
        return {
            table: await self.admin.fetchval(
                f"SELECT count(*) FROM {table} WHERE tenant_id=$1", tenant or self.tenant
            )
            for table in tables
        }

    async def scoped_counts(self, context_tenant, row_tenant, tables=CYCLE_TABLES):
        async with self.pool.acquire() as conn, conn.transaction():
            await self.store._set_rls_tenant(conn, context_tenant)
            return {
                table: await conn.fetchval(
                    f"SELECT count(*) FROM {table} WHERE tenant_id=$1", row_tenant
                )
                for table in tables
            }

    async def reset_state(self):
        # Borrow both connections simultaneously so this observes every pooled session.
        async with self.pool.acquire() as first, self.pool.acquire() as second:
            rows = []
            for conn in (first, second):
                rows.append(
                    {
                        "transaction_active": conn.is_in_transaction(),
                        "current_tenant": await conn.fetchval(
                            "SELECT NULLIF(current_setting('app.current_tenant',true),'')"
                        ),
                        "legacy_tenant": await conn.fetchval(
                            "SELECT NULLIF(current_setting('app.tenant_id',true),'')"
                        ),
                    }
                )
        assert self.pool.get_idle_size() == self.pool.get_size()
        assert all(
            not r["transaction_active"]
            and r["current_tenant"] is None
            and r["legacy_tenant"] is None
            for r in rows
        ), rows
        return rows

    async def late_failure(self):
        await self.admin.execute(f"""
        CREATE FUNCTION {self.trigger}() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.tenant_id = '{self.tenant}'::uuid THEN
            RAISE EXCEPTION 'phase10_synthetic_last_write_failure';
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER {self.trigger} BEFORE INSERT ON model_rollback_history_runtime
        FOR EACH ROW EXECUTE FUNCTION {self.trigger}();
        """)

    async def remove_late_failure(self):
        await self.admin.execute(
            f"DROP TRIGGER IF EXISTS {self.trigger} ON model_rollback_history_runtime; DROP FUNCTION IF EXISTS {self.trigger}()"
        )


def test_a_phase9_cycle_refused_for_its_time_stores_no_plan(monkeypatch):
    async def scenario():
        async with Live(monkeypatch) as live:
            for as_of, status, plans in (("2026-12-27T10:00:00", 422, 0), (None, 200, 1)):
                state = {
                    "field_id": str(live.field),
                    "tenant_id": str(live.tenant),
                    "truths": {"water_stress": 0.8},
                    "confidence": 0.9,
                    "state": {"as_of_time": as_of},
                }
                response = await live.client.post(
                    "/v1/phase9/autonomy/cycle",
                    json={
                        "canonical_runtime": {
                            "runtime_id": "phase9-time",
                            "tenant_id": str(live.tenant),
                            "field_id": str(live.field),
                            "recommendation_lifecycle": {
                                "recommendation_id": "phase9-time-rec",
                                "source_state_id": "phase9-time-state",
                                "field_id": str(live.field),
                                "tenant_id": str(live.tenant),
                                "status": "approved",
                                "decision": {"operator_approved": True},
                            },
                            "canonical_state": state,
                        },
                        "mode": "shadow",
                    },
                )
                assert response.status_code == status, response.text
                stored = await live.admin.fetchval(
                    "SELECT count(*) FROM autonomous_execution_plan WHERE tenant_id=$1", live.tenant
                )
                assert stored == plans, as_of

    asyncio.run(scenario())


def test_real_phase9_http_output_completes_phase10_snapshot(monkeypatch):
    async def scenario():
        async with Live(monkeypatch) as live:
            recommendation = {
                "recommendation_id": "phase10-fresh-rec",
                "source_state_id": "phase10-fresh-state",
                "field_id": str(live.field),
                "tenant_id": str(live.tenant),
                "status": "approved",
                "decision": {"operator_approved": True},
            }
            p9 = await live.client.post(
                "/v1/phase9/autonomy/cycle",
                json={
                    "canonical_runtime": {
                        "runtime_id": "phase10-upstream",
                        "tenant_id": str(live.tenant),
                        "field_id": str(live.field),
                        "recommendation_lifecycle": recommendation,
                        "canonical_state": {
                            "field_id": str(live.field),
                            "tenant_id": str(live.tenant),
                            "truths": {"water_stress": 0.8},
                            "confidence": 0.9,
                        },
                    },
                    "mode": "shadow",
                },
            )
            assert p9.status_code == 200, p9.text
            before = await live.counts()
            response = await live.client.post(CYCLE, json={"phase9_cycle": p9.json()})
            after = await live.counts()
            proof(
                "upstream_phase9_to_phase10",
                status=response.status_code,
                before=before,
                after=after,
                errors=live.exceptions,
            )
            assert response.status_code == 200, response.text
            assert response.json()["runtime_persistence"]["persisted"] is True
            assert after["point_in_time_snapshots_runtime"] == 1
            snapshot = response.json()["feature_store_runtime"]["point_in_time_snapshot"]
            stored = await live.admin.fetchval(
                "SELECT as_of FROM point_in_time_snapshots_runtime WHERE tenant_id=$1 AND snapshot_id=$2",
                live.tenant,
                snapshot["snapshot_id"],
            )
            assert stored == datetime.fromisoformat(snapshot["as_of"])
            await live.reset_state()

    asyncio.run(scenario())


def test_last_write_failure_rolls_back_every_cycle_table_and_retry_is_complete(monkeypatch):
    async def scenario():
        async with Live(monkeypatch) as live:
            from api import decision_service_client

            mirrored = []

            async def mirror(payload, **kwargs):
                # A separate PostgreSQL connection must see the entire commit.
                mirrored.append(await live.counts())
                return {"persisted": False, "reason": "test_mirror_boundary"}

            monkeypatch.setattr(decision_service_client, "record_learning_update", mirror)
            body = cycle_body(live.tenant, live.field, models=True)
            await live.late_failure()
            before = await live.counts()
            response = await live.client.post(CYCLE, json=body)
            after = await live.counts()
            reset = await live.reset_state()
            proof(
                "last_write_rollback",
                status=response.status_code,
                before=before,
                after=after,
                mirrored=mirrored,
                reset=reset,
                errors=live.exceptions,
            )
            assert response.status_code == 500
            assert after == before, "a failed cycle must not leave any earlier row committed"
            assert any(
                "phase10_synthetic_last_write_failure" in e["message"] for e in live.exceptions
            )
            assert mirrored == [], "a rolled-back local update must never be mirrored"
            await live.remove_late_failure()
            retry = await live.client.post(CYCLE, json=body)
            assert retry.status_code == 200, retry.text
            final = await live.counts()
            assert all(final[t] > before[t] for t in CYCLE_TABLES), final
            assert mirrored == [final], "best-effort mirror runs after the complete local commit"
            replay = await live.client.post(CYCLE, json=body)
            assert replay.status_code == 200, replay.text
            assert replay.json()["cycle_id"] == retry.json()["cycle_id"]
            assert await live.counts() == final, (
                "fixed temporal input keeps deterministic row identities"
            )
            assert len(mirrored) == 2, "mirror is retryable and may receive an exact resend"
            await live.reset_state()

    asyncio.run(scenario())


def test_mirror_failure_keeps_the_complete_committed_cycle(monkeypatch):
    async def scenario():
        async with Live(monkeypatch) as live:
            from api import decision_service_client

            observed = []

            async def unavailable(*args, **kwargs):
                observed.append(await live.counts())
                raise RuntimeError("synthetic mirror unavailable")

            monkeypatch.setattr(decision_service_client, "record_learning_update", unavailable)
            response = await live.client.post(
                CYCLE, json=cycle_body(live.tenant, live.field, models=True)
            )
            final = await live.counts()
            proof(
                "mirror_failure",
                status=response.status_code,
                committed=final,
                at_mirror=observed,
                errors=live.exceptions,
            )
            assert response.status_code == 200, response.text
            assert response.json()["runtime_persistence"]["persisted"] is True
            assert observed == [final] and all(final.values())
            await live.reset_state()

    asyncio.run(scenario())


@pytest.mark.parametrize("alias_state", ["acknowledged", "newer_promotion"])
def test_replay_preserves_acknowledged_or_superseding_alias(monkeypatch, alias_state):
    async def scenario():
        async with Live(monkeypatch) as live:
            from starlette.requests import Request

            from shared.continuous_learning_phase10 import run_phase10_learning_cycle

            body = cycle_body(live.tenant, live.field, models=True)
            result = run_phase10_learning_cycle(**body)
            # Seed through the real writer without the independent timestamp bug
            # masking this regression on the unmodified base.
            request = Request(
                {
                    "type": "http",
                    "app": live.main.app,
                    "headers": [(b"x-tenant-id", str(live.tenant).encode())],
                }
            )
            model_outputs = {"model_registry_runtime": result["model_registry_runtime"]}
            await live.store.persist_phase10_learning_outputs(request, model_outputs)
            serving = result["model_registry_runtime"]["serving_promotion"]
            alias = serving["alias"]
            if alias_state == "newer_promotion":
                await live.admin.execute(
                    "INSERT INTO model_promotion_history_runtime "
                    "(tenant_id,promotion_id,alias,decision,target_model_id,status) "
                    "VALUES($1,'phase10-newer',$2,'promote','phase10-newer-model','requested')",
                    live.tenant,
                    alias,
                )
                await live.admin.execute(
                    "UPDATE model_serving_aliases_runtime SET promotion_id='phase10-newer', "
                    "model_id='phase10-newer-model' WHERE tenant_id=$1 AND alias=$2",
                    live.tenant,
                    alias,
                )
            # This fixture represents an acknowledgement already recorded by its
            # owner. It does not assert any live serving backend was contacted.
            await live.admin.execute(
                "UPDATE model_serving_aliases_runtime SET status='active' WHERE tenant_id=$1 AND alias=$2",
                live.tenant,
                alias,
            )

            async def state():
                return dict(
                    await live.admin.fetchrow(
                        "SELECT model_id,promotion_id,status,xmin::text FROM model_serving_aliases_runtime "
                        "WHERE tenant_id=$1 AND alias=$2",
                        live.tenant,
                        alias,
                    )
                )

            before = await state()
            await live.store.persist_phase10_learning_outputs(request, model_outputs)
            after_direct_replay = await state()
            proof(
                "alias_replay_" + alias_state,
                before=before,
                after_direct_replay=after_direct_replay,
            )
            assert after_direct_replay == before, (
                "replaying a known promotion must not rewind its alias"
            )
            response = await live.client.post(CYCLE, json=body)
            assert response.status_code == 200, response.text
            assert await state() == before
            proof(
                "alias_replay_" + alias_state,
                before=before,
                after_direct_replay=after_direct_replay,
                http_status=response.status_code,
                after_http_replay=await state(),
                reset=await live.reset_state(),
            )

    asyncio.run(scenario())


def test_strict_owner_boundary_requires_proof_and_never_writes_a_local_learning_update(monkeypatch):
    """Real local SQL; only the external owner's acknowledgement is a test double.

    The remote receipt is not part of the local PostgreSQL transaction. Its exact
    resend is allowed after a local rollback; no distributed atomicity is claimed.
    """

    async def scenario():
        async with Live(monkeypatch) as live:
            from api import decision_service_client
            from api.decision_sor_mode import get_platform_decision_sor_mode

            monkeypatch.setenv("SAHOOL_DECISION_WRITE_MODE", "decision_service_sor")
            for gate in (
                "DECISION_SERVICE_SOR_ENABLED",
                "DECISION_SERVICE_MIGRATIONS_VERIFIED",
                "DECISION_SERVICE_BACKFILL_VERIFIED",
                "DECISION_SERVICE_TENANT_ISOLATION_VERIFIED",
                "DECISION_SERVICE_OUTBOX_VERIFIED",
                "DECISION_SERVICE_STAGING_CUTOVER_APPROVED",
                "DECISION_SERVICE_PRODUCTION_CUTOVER_APPROVED",
            ):
                monkeypatch.setenv(gate, "true")
            assert get_platform_decision_sor_mode().strict_decision_service_required
            remote_receipts, modeled_remote_rows = [], {}
            wrong_tenant = True

            async def external_owner(payload, *, tenant_id):
                key = (tenant_id, payload["update_id"])
                receipt = {
                    "authoritative": True,
                    "persisted": True,
                    "tenant_id": str(live.other) if wrong_tenant else tenant_id,
                    "update_id": payload["update_id"],
                    "write": "unchanged" if key in modeled_remote_rows else "inserted",
                    "review_status": payload["review_status"],
                    "agronomically_approved": payload["agronomically_approved"],
                }
                if not wrong_tenant:
                    modeled_remote_rows[key] = dict(payload)
                remote_receipts.append(receipt)
                return receipt

            monkeypatch.setattr(decision_service_client, "record_learning_update", external_owner)
            body = cycle_body(live.tenant, live.field, models=True)
            unproven = await live.client.post(CYCLE, json=body)
            assert unproven.status_code == 500
            assert not any((await live.counts()).values())
            assert any("tenant_id" in e["message"] for e in live.exceptions)
            await live.reset_state()

            wrong_tenant = False
            await live.late_failure()
            failed = await live.client.post(CYCLE, json=body)
            failed_counts = await live.counts()
            assert failed.status_code == 500
            assert not any(failed_counts.values())
            assert len(modeled_remote_rows) == 1  # Local rollback cannot undo a remote ack.
            assert any(
                "phase10_synthetic_last_write_failure" in e["message"] for e in live.exceptions
            )
            await live.reset_state()

            await live.remove_late_failure()
            retry = await live.client.post(CYCLE, json=body)
            final = await live.counts()
            assert retry.status_code == 200, retry.text
            assert remote_receipts[-1]["write"] == "unchanged"
            assert final["online_learning_updates"] == 0
            assert all(final[t] > 0 for t in CYCLE_TABLES if t != "online_learning_updates")
            assert len(modeled_remote_rows) == 1
            proof(
                "strict_external_owner_boundary",
                remote_ack_is_test_double=True,
                unproven_status=unproven.status_code,
                local_failure_status=failed.status_code,
                local_after_failure=failed_counts,
                retry_status=retry.status_code,
                local_after_retry=final,
                remote_receipts=remote_receipts,
                reset=await live.reset_state(),
            )

    asyncio.run(scenario())


def test_concurrent_tenants_keep_separate_rows_and_reset_both_rls_settings(monkeypatch):
    async def scenario():
        async with Live(monkeypatch) as live:
            responses = await asyncio.gather(
                *[
                    live.client.post(
                        CYCLE, json=cycle_body(tenant, live.field), headers=live.headers(tenant)
                    )
                    for tenant in (live.tenant, live.other)
                ]
            )
            assert [r.status_code for r in responses] == [200, 200], [r.text for r in responses]
            for tenant, foreign in ((live.tenant, live.other), (live.other, live.tenant)):
                own = await live.counts(tenant)
                assert await live.scoped_counts(tenant, tenant) == own
                assert not any((await live.scoped_counts(tenant, foreign)).values())
                assert own["point_in_time_snapshots_runtime"] == 1
            proof(
                "concurrent_tenants",
                first=await live.counts(),
                second=await live.counts(live.other),
                reset=await live.reset_state(),
            )

    asyncio.run(scenario())


def test_dataset_iso_event_times_persist_and_exact_replay_does_not_duplicate(monkeypatch):
    async def scenario():
        async with Live(monkeypatch) as live:
            body = {"records": records(live.tenant)}
            first = await live.client.post(DATASET, json=body)
            counts = await live.counts(tables=DATASET_TABLES)
            proof(
                "dataset_iso_time", status=first.status_code, counts=counts, errors=live.exceptions
            )
            assert first.status_code == 200, first.text
            assert counts == {
                "feature_set_specs": 1,
                "training_datasets": 1,
                "online_feature_values": 12,
            }
            event = await live.admin.fetchval(
                "SELECT min(event_time) FROM online_feature_values WHERE tenant_id=$1", live.tenant
            )
            assert event == datetime(2026, 6, 25, 21, tzinfo=UTC)
            replay = await live.client.post(DATASET, json=body)
            assert replay.status_code == 200
            assert await live.counts(tables=DATASET_TABLES) == counts
            await live.reset_state()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "bad_time", ["2026-06-26T10:00:00", "not-a-time", 42], ids=["naive", "malformed", "wrong_type"]
)
def test_bad_dataset_event_time_is_422_before_any_row_is_written(monkeypatch, bad_time):
    async def scenario():
        async with Live(monkeypatch) as live:
            rows = records(live.tenant)
            rows[-1]["event_time"] = bad_time
            response = await live.client.post(DATASET, json={"records": rows})
            counts = await live.counts(tables=DATASET_TABLES)
            proof(
                "dataset_bad_time_"
                + str(type(bad_time).__name__)
                + ("_naive" if "2026" in str(bad_time) else ""),
                status=response.status_code,
                counts=counts,
            )
            assert response.status_code == 422, response.text
            assert response.json()["detail"]["code"] == "invalid_phase_timestamp"
            assert not any(counts.values())
            await live.reset_state()

    asyncio.run(scenario())


def test_phase9_feature_batch_binds_iso_event_time_to_real_postgres(monkeypatch):
    async def scenario():
        async with Live(monkeypatch) as live:
            from starlette.requests import Request

            request = Request(
                {
                    "type": "http",
                    "app": live.main.app,
                    "headers": [(b"x-tenant-id", str(live.tenant).encode())],
                }
            )
            row = {
                **records(live.tenant)[0],
                "feature_id": "phase9-" + uuid.uuid4().hex,
                "feature_set": "phase9-local",
            }
            result = await live.store.persist_phase9_feature_batch(
                request, {"tenant_id": str(live.tenant)}, [row]
            )
            assert result["persisted"] is True
            stored = await live.admin.fetchval(
                "SELECT event_time FROM field_feature_store_candidate WHERE tenant_id=$1 AND feature_id=$2",
                live.tenant,
                row["feature_id"],
            )
            assert stored == datetime.fromisoformat(row["event_time"])
            await live.reset_state()

    asyncio.run(scenario())


@pytest.mark.parametrize("metric", [True, "not-numeric"], ids=["boolean", "nonnumeric"])
def test_cycle_invalid_model_metrics_are_client_errors_without_partial_rows(monkeypatch, metric):
    async def scenario():
        async with Live(monkeypatch) as live:
            body = cycle_body(live.tenant, live.field, models=True)
            body["champion_model"]["metrics"]["score"] = metric
            response = await live.client.post(CYCLE, json=body)
            assert response.status_code == 422, response.text
            assert not any((await live.counts()).values())

    asyncio.run(scenario())


def test_blocked_then_promoted_pair_moves_the_alias(monkeypatch):
    async def scenario():
        async with Live(monkeypatch) as live:
            from starlette.requests import Request

            from shared.continuous_learning_phase10 import run_phase10_learning_cycle

            request = Request(
                {
                    "type": "http",
                    "app": live.main.app,
                    "headers": [(b"x-tenant-id", str(live.tenant).encode())],
                }
            )
            blocked_body = cycle_body(live.tenant, live.field, models=True)
            blocked_body["challenger_model"]["metrics"] = {"score": 0.5}
            blocked = run_phase10_learning_cycle(**blocked_body)["model_registry_runtime"]
            promoted_body = cycle_body(live.tenant, live.field, models=True)
            promoted = run_phase10_learning_cycle(**promoted_body)["model_registry_runtime"]
            assert blocked["serving_promotion"]["decision"] == "blocked"
            assert promoted["serving_promotion"]["decision"] == "promote"
            await live.store.persist_phase10_learning_outputs(
                request, {"model_registry_runtime": blocked}
            )
            await live.store.persist_phase10_learning_outputs(
                request, {"model_registry_runtime": promoted}
            )
            row = await live.admin.fetchrow(
                "SELECT model_id, status FROM model_serving_aliases_runtime "
                "WHERE tenant_id=$1 AND alias=$2",
                live.tenant,
                promoted["serving_promotion"]["alias"],
            )
            proof(
                "blocked_then_promoted",
                blocked_id=blocked["serving_promotion"]["promotion_id"],
                promoted_id=promoted["serving_promotion"]["promotion_id"],
                alias=dict(row) if row else None,
            )
            assert row is not None, "the promote decision never reached the serving alias"
            assert row["model_id"] == promoted["serving_promotion"]["target_model_id"]

    asyncio.run(scenario())


def test_a_promote_recorded_under_the_older_identity_does_not_move_the_alias_again(monkeypatch):
    """The decision joined the promotion identity, so a promote cycle recorded before that
    change has an older promotion_id. Its resend derives the new id and inserts a history row;
    the alias must still stay where its owner left it (acknowledged here)."""

    async def scenario():
        async with Live(monkeypatch) as live:
            from starlette.requests import Request

            from shared.continuous_learning_phase10 import run_phase10_learning_cycle

            request = Request(
                {
                    "type": "http",
                    "app": live.main.app,
                    "headers": [(b"x-tenant-id", str(live.tenant).encode())],
                }
            )
            body = cycle_body(live.tenant, live.field, models=True)
            runtime = run_phase10_learning_cycle(**body)["model_registry_runtime"]
            serving = runtime["serving_promotion"]
            assert serving["decision"] == "promote"
            # The earlier promote, as the previous code stored it: same alias and pair, the
            # id the previous code derived, and an alias its owner has since acknowledged.
            legacy_id = serving["legacy_promotion_id"]
            assert legacy_id != serving["promotion_id"]
            await live.admin.execute(
                "INSERT INTO model_promotion_history_runtime "
                "(tenant_id,promotion_id,alias,decision,target_model_id,previous_model_id,"
                "challenger_model_id) VALUES($1,$6,$2,'promote',$3,$4,$5)",
                live.tenant,
                serving["alias"],
                serving["target_model_id"],
                serving["previous_model_id"],
                serving["challenger_model_id"],
                legacy_id,
            )
            await live.admin.execute(
                "INSERT INTO model_serving_aliases_runtime "
                "(tenant_id,alias,model_id,previous_model_id,promotion_id,status) "
                "VALUES($1,$2,$3,$4,$5,'active')",
                live.tenant,
                serving["alias"],
                serving["target_model_id"],
                serving["previous_model_id"],
                legacy_id,
            )

            async def alias_state():
                return dict(
                    await live.admin.fetchrow(
                        "SELECT model_id,promotion_id,status FROM model_serving_aliases_runtime "
                        "WHERE tenant_id=$1 AND alias=$2",
                        live.tenant,
                        serving["alias"],
                    )
                )

            before = await alias_state()
            await live.store.persist_phase10_learning_outputs(
                request, {"model_registry_runtime": runtime}
            )
            after = await alias_state()
            replay = dict(
                await live.admin.fetchrow(
                    "SELECT status, status_reason FROM model_promotion_history_runtime "
                    "WHERE tenant_id=$1 AND promotion_id=$2",
                    live.tenant,
                    serving["promotion_id"],
                )
            )
            proof("older_identity_resend", before=before, after=after, replay=replay)
            assert after == before, "a promotion already recorded must not reset its alias"
            # The model worker claims status='pending' rows; a pending replay row would be
            # republished and reset the alias to pending_external_ack (Devin on #1772).
            assert replay == {
                "status": "skipped",
                "status_reason": f"replay_of:{legacy_id}",
            }

    asyncio.run(scenario())


def _request(live):
    from starlette.requests import Request

    return Request(
        {
            "type": "http",
            "app": live.main.app,
            "headers": [(b"x-tenant-id", str(live.tenant).encode())],
        }
    )


async def _alias(live, alias):
    row = await live.admin.fetchrow(
        "SELECT model_id,promotion_id,status FROM model_serving_aliases_runtime "
        "WHERE tenant_id=$1 AND alias=$2",
        live.tenant,
        alias,
    )
    return dict(row) if row else None


def test_a_temporally_blocked_cycle_then_a_safe_cycle_moves_the_alias(monkeypatch):
    """Lab receipt 1772-v3: the temporal block was applied after the promotion id was derived,
    so the blocked row took the promote's id and the later safe promote was dropped as a
    resend. Through `run_phase10_learning_cycle`, not a hand-built payload."""

    async def scenario():
        async with Live(monkeypatch) as live:
            from shared.continuous_learning_phase10 import run_phase10_learning_cycle

            unsafe_body = cycle_body(live.tenant, live.field, models=True)
            # Available after the prediction it would feed: point-in-time unsafe.
            unsafe_body["phase9_cycle"]["feature_store_batch"][0]["available_at"] = (
                "2026-06-26T05:00:00+03:00"
            )
            blocked = run_phase10_learning_cycle(**unsafe_body)["model_registry_runtime"]
            promoted = run_phase10_learning_cycle(
                **cycle_body(live.tenant, live.field, models=True)
            )["model_registry_runtime"]
            b, p = blocked["serving_promotion"], promoted["serving_promotion"]
            assert b["decision"] == "blocked"
            assert b["reasons"] == ["temporal_integrity_unverified"]
            assert p["decision"] == "promote"
            assert b["promotion_id"] != p["promotion_id"]

            request = _request(live)
            await live.store.persist_phase10_learning_outputs(
                request, {"model_registry_runtime": blocked}
            )
            assert await _alias(live, p["alias"]) is None
            model_lineage = (
                "SELECT model_id, dataset_version_id FROM model_versions_runtime WHERE tenant_id=$1"
            )
            assert not await live.admin.fetch(model_lineage, live.tenant)
            await live.store.persist_phase10_learning_outputs(
                request, {"model_registry_runtime": promoted}
            )
            assert dict(await live.admin.fetch(model_lineage, live.tenant)) == {
                promoted[role]["model_id"]: promoted[role]["dataset_version_id"]
                for role in ("champion", "challenger")
            }
            history = await live.admin.fetch(
                "SELECT promotion_id, decision FROM model_promotion_history_runtime "
                "WHERE tenant_id=$1 ORDER BY decision",
                live.tenant,
            )
            alias = await _alias(live, p["alias"])
            proof(
                "temporal_block_then_promote",
                blocked_id=b["promotion_id"],
                promoted_id=p["promotion_id"],
                history=[dict(r) for r in history],
                alias=alias,
            )
            assert {(r["promotion_id"], r["decision"]) for r in history} == {
                (b["promotion_id"], "blocked"),
                (p["promotion_id"], "promote"),
            }
            assert alias is not None, "the safe promote never reached the serving alias"
            assert alias["model_id"] == p["target_model_id"]
            assert alias["promotion_id"] == p["promotion_id"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "earlier",
    ["another_policy", "another_tenant", "blocked_under_legacy_id"],
)
def test_an_earlier_promote_that_is_not_this_promotion_does_not_hold_the_alias(
    monkeypatch, earlier
):
    """Only the promote recorded under this promotion's own legacy id is a resend. A promote of
    the same pair under another id (another policy) or under another tenant is a different
    promotion and must not stop the alias moving. Nor does a *blocked* row under the legacy id:
    the previous code stored blocked cycles under that id too, and a block moved nothing (lab
    1772-v4, mutant N2: the guard without `decision = 'promote'`)."""

    async def scenario():
        async with Live(monkeypatch) as live:
            from shared.continuous_learning_phase10 import run_phase10_learning_cycle

            runtime = run_phase10_learning_cycle(
                **cycle_body(live.tenant, live.field, models=True)
            )["model_registry_runtime"]
            serving = runtime["serving_promotion"]
            decision = "promote"
            if earlier == "another_policy":
                tenant, promotion_id = live.tenant, "prom_another_policy"
            elif earlier == "another_tenant":
                tenant, promotion_id = live.other, serving["legacy_promotion_id"]
            else:
                tenant, promotion_id = live.tenant, serving["legacy_promotion_id"]
                decision = "blocked"
            await live.admin.execute(
                "INSERT INTO model_promotion_history_runtime "
                "(tenant_id,promotion_id,alias,decision,target_model_id,previous_model_id,"
                "challenger_model_id) VALUES($1,$2,$3,$7,$4,$5,$6)",
                tenant,
                promotion_id,
                serving["alias"],
                serving["target_model_id"],
                serving["previous_model_id"],
                serving["challenger_model_id"],
                decision,
            )
            await live.store.persist_phase10_learning_outputs(
                _request(live), {"model_registry_runtime": runtime}
            )
            alias = await _alias(live, serving["alias"])
            proof(f"earlier_promote_{earlier}", alias=alias)
            assert alias is not None, "a different earlier promotion held the alias"
            assert alias["promotion_id"] == serving["promotion_id"]

    asyncio.run(scenario())


def test_a_blocked_cycle_is_not_closed_as_a_replay_of_an_earlier_promote(monkeypatch):
    """A blocked cycle shares its pair's legacy id with the promote the previous code stored.
    Its history row is a new decision, not a resend of that promote, so it must keep the status
    a new row gets and carry no `replay_of` reason (lab 1772-v4, mutant N3: the replay check
    without `decision == "promote"`)."""

    async def scenario():
        async with Live(monkeypatch) as live:
            from shared.continuous_learning_phase10 import run_phase10_learning_cycle

            unsafe_body = cycle_body(live.tenant, live.field, models=True)
            unsafe_body["phase9_cycle"]["feature_store_batch"][0]["available_at"] = (
                "2026-06-26T05:00:00+03:00"
            )
            blocked = run_phase10_learning_cycle(**unsafe_body)["model_registry_runtime"]
            b = blocked["serving_promotion"]
            assert b["decision"] == "blocked"
            legacy_id = b["legacy_promotion_id"]
            assert legacy_id != b["promotion_id"]
            await live.admin.execute(
                "INSERT INTO model_promotion_history_runtime "
                "(tenant_id,promotion_id,alias,decision,target_model_id,previous_model_id,"
                "challenger_model_id) VALUES($1,$2,$3,'promote',$4,$5,$6)",
                live.tenant,
                legacy_id,
                b["alias"],
                b["challenger_model_id"],
                b["previous_model_id"],
                b["challenger_model_id"],
            )
            await live.store.persist_phase10_learning_outputs(
                _request(live), {"model_registry_runtime": blocked}
            )
            row = dict(
                await live.admin.fetchrow(
                    "SELECT decision, status, status_reason FROM model_promotion_history_runtime "
                    "WHERE tenant_id=$1 AND promotion_id=$2",
                    live.tenant,
                    b["promotion_id"],
                )
            )
            proof("blocked_after_legacy_promote", row=row, legacy_id=legacy_id)
            assert row == {"decision": "blocked", "status": "pending", "status_reason": None}

    asyncio.run(scenario())
