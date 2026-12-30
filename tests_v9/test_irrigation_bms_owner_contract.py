"""Owner BMS proof and recommendation-only graph safety: synthetic and live lanes."""

import copy
import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from api import persisted_canonical_repositories as repo


def _signed(row):
    observation = row["evidence"]["bms_observation"]
    row["evidence_digest"] = hashlib.sha256(
        json.dumps(
            observation, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()
    return row


def _owner_row(now):
    scope = {
        k: uuid4()
        for k in ("tenant_id", "project_id", "energy_system_id", "battery_id")
    }
    return _signed(
        {
            **scope,
            "chemistry": "lifepo4",
            "nominal_energy_kwh": 400,
            "usable_energy_kwh": 160,
            "continuous_power_kw": 80,
            "maximum_charge_kw": 60,
            "maximum_discharge_kw": 70,
            "minimum_soc_percent": 20,
            "emergency_reserve_percent": 10,
            "live_soc_percent": 70,
            "state_of_health_percent": 95,
            "temperature_c": 28,
            "bms_status": "ready",
            "measured_at": now - timedelta(seconds=5),
            "certification_status": "certified",
            "evidence": {
                "bms_observation": {
                    **{k: str(v) for k, v in scope.items()},
                    "exclusive_project_id": str(scope["project_id"]),
                    "schema_version": "owner_bms_observation.v1",
                    "source_digest": "a" * 64,
                    "source_ref": "synthetic-owner-evidence",
                    "physical_identity_digest": hashlib.sha256(
                        str(scope["battery_id"]).encode()
                    ).hexdigest(),
                    "observed_at": (now - timedelta(seconds=5)).isoformat(),
                    "valid_until": (now + timedelta(seconds=55)).isoformat(),
                    "maximum_age_seconds": 60,
                    "chemistry": "lifepo4",
                    "bms_status": "ready",
                    "usable_energy_kwh": 160,
                    "minimum_soc_percent": 20,
                    "emergency_reserve_percent": 10,
                    "soc_percent": 70,
                    "state_of_health_percent": 95,
                    "temperature_c": 28,
                    "effective_dc_capacity_kwh": 360,
                    "dc_to_ac_discharge_efficiency": 0.9,
                    "available_discharge_energy_kwh": 100.1234569,
                    "maximum_charge_kw": 50,
                    "maximum_discharge_kw": 60,
                }
            },
        }
    )


def _scope(row):
    return {k: row[k] for k in ("tenant_id", "project_id", "energy_system_id")}


class _Rows:
    def __init__(self, rows, transaction=True):
        self.rows, self.transaction, self.calls = rows, transaction, []

    def is_in_transaction(self):
        return self.transaction

    async def fetch(self, query, *args):
        self.calls.append(args)
        assert "app.current_tenant" in query
        assert "e.project_id=$2" in query
        assert "FOR SHARE OF b, e" in query
        assert "certification_status=" not in query
        assert "LIMIT 2" in query
        return self.rows


@pytest.mark.asyncio
async def test_owner_bms_exact_snapshot_and_conservative_floor(monkeypatch):
    now = datetime.now(UTC)
    row = _owner_row(now)
    conn = _Rows([row])
    monkeypatch.setattr(repo, "owner_db", lambda conn: conn)
    result = await repo.load_certified_battery_observation(conn, now=now, **_scope(row))
    assert conn.calls == [tuple(_scope(row).values())]
    assert result["battery"]["available_discharge_energy_kwh"] == 100.123456
    assert result["canonical_observation"]["reserve_soc_percent"] == 20
    assert result["canonical_observation"]["maximum_discharge_kw"] == 60
    assert result["source_observation_digest"] == row["evidence_digest"]
    assert (
        result["physical_identity_digest"]
        == row["evidence"]["bms_observation"]["physical_identity_digest"]
    )
    assert result["exclusive_project_id"] == str(row["project_id"])
    canonical_digest = hashlib.sha256(
        json.dumps(
            result["canonical_observation"], sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
    assert result["battery_observation_digest"] == canonical_digest
    assert result["system_binding"]["battery_id"] == str(row["battery_id"])


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r, o, t: o.update(tenant_id=str(uuid4())),
        lambda r, o, t: o.update(project_id=str(uuid4())),
        lambda r, o, t: o.update(energy_system_id=str(uuid4())),
        lambda r, o, t: o.update(battery_id=str(uuid4())),
        lambda r, o, t: o.update(exclusive_project_id=str(uuid4())),
        lambda r, o, t: o.update(source_digest="not-a-digest"),
        lambda r, o, t: o.update(source_ref=" "),
        lambda r, o, t: o.update(physical_identity_digest=None),
        lambda r, o, t: o.update(schema_version="future"),
        lambda r, o, t: o.update(valid_until=t.isoformat()),
        lambda r, o, t: (
            o.update(observed_at=(t + timedelta(seconds=1)).isoformat()),
            r.update(measured_at=t + timedelta(seconds=1)),
        ),
        lambda r, o, t: o.update(observed_at=t.replace(tzinfo=None).isoformat()),
        lambda r, o, t: o.update(maximum_age_seconds=59),
        lambda r, o, t: r.update(measured_at=t),
        lambda r, o, t: r.update(certification_status="rejected"),
        lambda r, o, t: r.update(live_soc_percent=69),
        lambda r, o, t: o.update(effective_dc_capacity_kwh=401),
        lambda r, o, t: o.update(available_discharge_energy_kwh=161),
        lambda r, o, t: o.update(
            effective_dc_capacity_kwh=100
        ),  # AC energy above reserve < budget.
        lambda r, o, t: o.update(maximum_charge_kw=81),
        lambda r, o, t: o.update(maximum_discharge_kw=0),
        lambda r, o, t: o.update(maximum_discharge_kw=0.0000001),  # Floors to zero.
        lambda r, o, t: o.update(soc_percent=True),
        lambda r, o, t: o.pop("dc_to_ac_discharge_efficiency"),
        lambda r, o, t: (r.update(temperature_c=46), o.update(temperature_c=46)),
        lambda r, o, t: (r.update(bms_status="fault"), o.update(bms_status="fault")),
    ],
)
def test_owner_bms_malformed_or_unsafe_signed_readings(mutate):
    now = datetime.now(UTC)
    row = _owner_row(now)
    mutate(row, row["evidence"]["bms_observation"], now)
    _signed(row)
    with pytest.raises(repo.CapabilityInputsUnavailable):
        repo._validated_certified_battery_observation(row, now=now, **_scope(row))


@pytest.mark.asyncio
async def test_owner_bms_missing_transaction_digest_or_duplicate_never_falls_back(
    monkeypatch,
):
    now = datetime.now(UTC)
    row = _owner_row(now)
    monkeypatch.setattr(repo, "owner_db", lambda conn: conn)
    conn = _Rows([row], transaction=False)
    with pytest.raises(repo.CapabilityInputsUnavailable):
        await repo.load_certified_battery_observation(conn, now=now, **_scope(row))
    assert conn.calls == []
    bad = copy.deepcopy(row)
    bad["evidence_digest"] = "b" * 64
    rejected = copy.deepcopy(row)
    rejected["certification_status"] = "rejected"
    for rows in ([], [bad], [row, rejected], [rejected], [row, row]):
        with pytest.raises(repo.CapabilityInputsUnavailable):
            await repo.load_certified_battery_observation(
                _Rows(rows), now=now, **_scope(row)
            )
    for k in _scope(row):
        mismatch = {**_scope(row), k: uuid4()}
        with pytest.raises(repo.CapabilityInputsUnavailable):
            await repo.load_certified_battery_observation(
                _Rows([row]), now=now, **mismatch
            )


@pytest.mark.asyncio
async def test_owner_bms_caller_clock_cannot_revive_expired_snapshot(monkeypatch):
    earlier = datetime.now(UTC) - timedelta(minutes=5)
    row = _owner_row(earlier)
    monkeypatch.setattr(repo, "owner_db", lambda conn: conn)
    with pytest.raises(repo.CapabilityInputsUnavailable):
        await repo.load_certified_battery_observation(
            _Rows([row]), now=earlier, **_scope(row)
        )


@pytest.mark.asyncio
async def test_revalidate_owner_source_new_reading_supersedes_product(monkeypatch):
    now = datetime.now(UTC)
    row = _owner_row(now)
    conn = _Rows([row])
    monkeypatch.setattr(repo, "owner_db", lambda conn: conn)
    result = await repo.load_certified_battery_observation(conn, now=now, **_scope(row))
    evidence = {
        "battery_horizon_ac_budget_kwh": 100.123456,
        "battery_observation": result["canonical_observation"],
        "battery_observation_digest": result["battery_observation_digest"],
        "battery_digest": result["source_observation_digest"],
    }
    await repo._revalidate_energy_bms_source(
        conn, {"evidence": evidence}, now=now, **_scope(row)
    )
    for key in ("battery_observation", "battery_observation_digest", "battery_digest"):
        corrupt = {**evidence, key: None}
        with pytest.raises(repo.CapabilityInputsUnavailable):
            await repo._revalidate_energy_bms_source(
                conn, {"evidence": corrupt}, now=now, **_scope(row)
            )
    # A new valid BMS reading must invalidate the old, still unexpired product.
    newer = copy.deepcopy(row)
    newer["measured_at"] = now
    newer["evidence"]["bms_observation"].update(
        observed_at=now.isoformat(),
        source_digest="c" * 64,
    )
    conn.rows = [_signed(newer)]
    with pytest.raises(repo.CapabilityInputsUnavailable):
        await repo._revalidate_energy_bms_source(
            conn, {"evidence": evidence}, now=now, **_scope(row)
        )
    # Grid/PV-only proof must not depend on BMS availability.
    conn.rows = []
    calls = len(conn.calls)
    await repo._revalidate_energy_bms_source(
        conn,
        {"evidence": {"battery_horizon_ac_budget_kwh": 0}},
        now=now,
        **_scope(row),
    )
    assert len(conn.calls) == calls


_SHARED_BLOCKER = "GRAPH_ENERGY::battery_shared_allocation_required"


@pytest.mark.asyncio
async def test_recommendation_only_graph_revalidates_current_stable_facts(monkeypatch):
    ids = {
        k: uuid4()
        for k in (
            "tenant_id",
            "project_id",
            "well_id",
            "pump_id",
            "machine_id",
            "controller_id",
            "energy_system_id",
        )
    }
    ids.update(field_id="field", season_id="season")
    payload = {
        **{k: str(v) for k, v in ids.items()},
        "status": "blocked",
        "operational_eligible": False,
        "blocking_reasons": [_SHARED_BLOCKER],
        "capability_digest": "a" * 64,
        "evidence": {
            "well_water_source_id": str(uuid4()),
            "sprinkler_package_id": str(uuid4()),
        },
        "generated_at": "old-generated",
        "hourly_envelopes": [{"value": 20}],
    }
    row = {
        **ids,
        "payload": payload,
        "status": "blocked",
        "operational_eligible": False,
        "capability_digest": payload["capability_digest"],
    }
    current = copy.deepcopy(payload)
    calls = []

    async def fetchrow(query, *args):
        assert "ORDER BY created_at DESC, capability_id DESC LIMIT 1 FOR SHARE" in query
        assert "capability_digest=$" not in query
        return row

    async def resolve(conn, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            status=current["status"],
            operational_eligible=current["operational_eligible"],
            blocking_reasons=current["blocking_reasons"],
            evidence=current["evidence"],
            to_dict=lambda: current,
        ), ids["well_id"]

    conn = SimpleNamespace(fetchrow=fetchrow)
    monkeypatch.setattr(repo, "_resolve_irrigation_capability_graph", resolve)
    args = {
        "tenant_id": str(ids["tenant_id"]),
        "field_id": ids["field_id"],
        "season_id": ids["season_id"],
        "capability_digest": payload["capability_digest"],
    }

    async def validate(recommend=True):
        return await repo.revalidate_persisted_irrigation_graph(
            conn, recommendation_only_shared_battery=recommend, **args
        )

    assert not await validate(False)
    assert not calls
    assert await validate()
    current["generated_at"] = "new-generated"
    current["capability_digest"] = "f" * 64
    assert await validate()  # Publication-time fields intentionally ignored.
    current["blocking_reasons"].append("SECOND_BLOCKER")
    assert not await validate()
    current["blocking_reasons"] = [_SHARED_BLOCKER]
    current["hourly_envelopes"][0]["value"] = 21
    assert not await validate()  # Stable fact drift.
    current["hourly_envelopes"][0]["value"] = 20
    payload["blocking_reasons"].append("SECOND_BLOCKER")
    assert not await validate()
    payload["blocking_reasons"] = [_SHARED_BLOCKER]
    row["capability_digest"] = "b" * 64
    before = len(calls)
    assert not await validate()
    assert len(calls) == before  # Newest snapshot never falls back to requested digest.


_DSN = os.getenv("IRRIGATION_CAPABILITY_DISPOSABLE_PG_DSN")
_REQUIRED = os.getenv("IRRIGATION_CAPABILITY_PUBLICATION_CERTIFICATION_REQUIRED") == "1"


@pytest.mark.integration
@pytest.mark.security
@pytest.mark.asyncio
@pytest.mark.skipif(not _DSN and not _REQUIRED, reason="requires disposable PostgreSQL")
async def test_owner_bms_live_pg_role_isolation_and_lock():
    """Actual owner schema, RLS role, tenant GUC and concurrent row lock, not device I/O."""
    if not _DSN:
        pytest.fail(
            "IRRIGATION_CAPABILITY_DISPOSABLE_PG_DSN is required for certification"
        )
    import asyncpg

    schema = "bms_" + uuid4().hex
    role = schema + "_app"
    db = await asyncpg.connect(_DSN)
    peer = None
    own, foreign = (_owner_row(datetime.now(UTC)) for _ in range(2))
    now = datetime.now(UTC)
    try:
        await db.execute(f"CREATE SCHEMA {schema}")
        await db.execute(f"CREATE ROLE {role} NOSUPERUSER NOBYPASSRLS NOINHERIT")
        await db.execute(f"SET search_path TO {schema}, public")
        await db.execute("""
            CREATE TABLE fields (field_id text PRIMARY KEY, tenant_id uuid, farm_id text);
            CREATE TABLE seasons (season_id text PRIMARY KEY, tenant_id uuid, field_id text, status text)
        """)
        migrations = Path(__file__).resolve().parents[1] / "migrations"
        for version in (168, 174):
            await db.execute(
                next(migrations.glob(f"v{version}_*.sql")).read_text(encoding="utf-8")
            )
        await db.execute(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
        await db.execute(
            f"GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA {schema} TO {role}"
        )
        for i, row in enumerate((own, foreign)):
            field_id, season_id = f"field{i}", f"season{i}"
            await db.execute(
                "INSERT INTO fields VALUES ($1,$2,'farm')", field_id, row["tenant_id"]
            )
            await db.execute(
                "INSERT INTO seasons VALUES ($1,$2,$3,'active')",
                season_id,
                row["tenant_id"],
                field_id,
            )
            await db.execute(
                "INSERT INTO irrigation_projects(id,tenant_id,field_id,season_id,name) VALUES ($1,$2,$3,$4,'project')",
                row["project_id"],
                row["tenant_id"],
                field_id,
                season_id,
            )
            await db.execute(
                "INSERT INTO irrigation_energy_systems(id,tenant_id,project_id,name,system_type) "
                "VALUES ($1,$2,$3,'energy','solar_grid_hybrid')",
                row["energy_system_id"],
                row["tenant_id"],
                row["project_id"],
            )
            await db.execute(
                """
                INSERT INTO irrigation_battery_systems(
                    id,tenant_id,energy_system_id,chemistry,nominal_energy_kwh,usable_energy_kwh,
                    continuous_power_kw,peak_power_kw,maximum_charge_kw,maximum_discharge_kw,
                    minimum_soc_percent,emergency_reserve_percent,live_soc_percent,
                    state_of_health_percent,temperature_c,bms_status,measured_at,certification_status,
                    evidence_digest,evidence
                ) VALUES ($1,$2,$3,'lifepo4',400,160,80,100,60,70,20,10,70,95,28,'ready',$4,
                          'certified',$5,$6::jsonb)
                """,
                row["battery_id"],
                row["tenant_id"],
                row["energy_system_id"],
                row["measured_at"],
                row["evidence_digest"],
                json.dumps(row["evidence"]),
            )
        peer = await asyncpg.connect(_DSN)
        await peer.execute(f"SET search_path TO {schema}, public")
        # No tenant context, then explicit non-bypass role and owner context.
        async with db.transaction():
            await db.execute(f"SET LOCAL ROLE {role}")
            with pytest.raises(repo.CapabilityInputsUnavailable):
                await repo.load_certified_battery_observation(
                    db, now=now, **_scope(own)
                )
            await db.execute(
                "SELECT set_config('app.current_tenant',$1,true)", str(own["tenant_id"])
            )
            result = await repo.load_certified_battery_observation(
                db, now=now, **_scope(own)
            )
            assert result["battery"]["available_discharge_energy_kwh"] == 100.123456
            # RLS and exact requested scope protect different tenant/project.
            with pytest.raises(repo.CapabilityInputsUnavailable):
                await repo.load_certified_battery_observation(
                    db, now=now, **_scope(foreign)
                )
            with pytest.raises(repo.CapabilityInputsUnavailable):
                await repo.load_certified_battery_observation(
                    db,
                    now=now,
                    **{**_scope(own), "project_id": uuid4()},
                )
            assert (
                await db.fetchval("SELECT count(*) FROM irrigation_battery_systems")
                == 1
            )
            async with peer.transaction():
                await peer.execute("SET LOCAL lock_timeout='250ms'")
                with pytest.raises(asyncpg.LockNotAvailableError):
                    await peer.execute(
                        "UPDATE irrigation_battery_systems SET certification_status='rejected' WHERE id=$1",
                        own["battery_id"],
                    )
        # Positive control: the update now works; the invalid current row is not hidden.
        assert (
            await peer.execute(
                "UPDATE irrigation_battery_systems SET certification_status='rejected' WHERE id=$1",
                own["battery_id"],
            )
            == "UPDATE 1"
        )
        async with db.transaction():
            await db.execute(f"SET LOCAL ROLE {role}")
            await db.execute(
                "SELECT set_config('app.current_tenant',$1,true)", str(own["tenant_id"])
            )
            with pytest.raises(repo.CapabilityInputsUnavailable):
                await repo.load_certified_battery_observation(
                    db, now=now, **_scope(own)
                )
    finally:
        if peer is not None:
            await peer.close()
        try:
            await db.execute(
                f"DROP SCHEMA IF EXISTS {schema} CASCADE; DROP ROLE IF EXISTS {role}"
            )
        finally:
            await db.close()
