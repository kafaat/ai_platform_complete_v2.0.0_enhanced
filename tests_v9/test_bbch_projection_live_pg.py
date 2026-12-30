"""Owner-backed phenology projection, real worker transactions and PostgreSQL outbox."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sahool_platform_path import ensure_platform_path

ensure_platform_path()

from api.canonical_phenology_state import (  # noqa: E402
    PhenologyEvidenceScope,
    PhenologyObservation,
    RemoteSensingStageEvidence,
    build_canonical_phenology_state,
    state_payload,
)
from api.persisted_canonical_repositories import (  # noqa: E402
    load_phenology_state,
    persist_phenology_state,
)
from workers.canonical_execution_learning_worker import handle_envelope  # noqa: E402

pytestmark = pytest.mark.integration
REQUIRED = os.getenv("BBCH_CERTIFICATION_REQUIRED") == "1"
ADMIN_URL = os.getenv("TEST_DATABASE_ADMIN_URL")
APP_URL = os.getenv("TEST_DATABASE_URL")
PROJECTED = "agronomy.phenology.projected"
CONTRACT = "canonical_phenology_state.v2"
REJECTED = "PHENOLOGY_PROJECTION_INVALID"
CULTIVAR = "bahouth-3"

if REQUIRED:
    import asyncpg
else:
    try:
        import asyncpg
    except ImportError:
        asyncpg = None


@dataclass(frozen=True)
class Season:
    tenant: UUID
    field: str
    season: str
    sowing_date: date
    as_of: datetime

    @property
    def scope(self):
        return PhenologyEvidenceScope(str(self.tenant), self.field, self.season, "wheat", CULTIVAR)

    def state(self, **overrides):
        inputs = {
            "tenant_id": str(self.tenant),
            "field_id": self.field,
            "season_id": self.season,
            "crop": "wheat",
            "cultivar_id": CULTIVAR,
            "sowing_date": self.sowing_date,
            "as_of": self.as_of,
        }
        return build_canonical_phenology_state(**(inputs | overrides))


@pytest_asyncio.fixture
async def projection_db() -> AsyncIterator[tuple[asyncpg.Connection, asyncpg.Pool]]:
    if asyncpg is None or not ADMIN_URL or not APP_URL:
        reason = "requires asyncpg, TEST_DATABASE_ADMIN_URL and TEST_DATABASE_URL"
        if REQUIRED:
            pytest.fail(reason)
        pytest.skip(reason)

    admin = await asyncpg.connect(ADMIN_URL, statement_cache_size=0)
    try:
        async with asyncpg.create_pool(
            APP_URL, min_size=1, max_size=2, statement_cache_size=0
        ) as pool:
            async with pool.acquire() as app:
                role = await app.fetchrow(
                    "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user"
                )
                assert role is not None
                if role["rolsuper"] or role["rolbypassrls"]:
                    reason = "requires an application role with NOSUPERUSER and NOBYPASSRLS"
                    if REQUIRED:
                        pytest.fail(reason)
                    pytest.skip(reason)
                rows = await app.fetch(
                    "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
                    "WHERE oid IN ('phenology_observations'::regclass, "
                    "'canonical_phenology_states'::regclass, 'canonical_projection_requests'::regclass, "
                    "'events'::regclass, 'event_outbox'::regclass)"
                )
                assert len(rows) == 5
                assert all(row["relrowsecurity"] and row["relforcerowsecurity"] for row in rows)
            yield admin, pool
    finally:
        await admin.close()


async def _seed(admin: asyncpg.Connection) -> Season:
    tenant = uuid4()
    field, season = (f"bbch-{uuid4().hex}" for _ in range(2))
    as_of = datetime.now(UTC) - timedelta(minutes=5)
    sowing_date = as_of.date() - timedelta(days=55)
    await admin.execute(
        "INSERT INTO fields (field_id, name, tenant_id, crop) VALUES ($1,$1,$2,'wheat')",
        field,
        tenant,
    )
    await admin.execute(
        "INSERT INTO seasons (season_id,tenant_id,field_id,crops,cultivar,sowing_date,status) "
        "VALUES ($1,$2,$3,'[\"wheat\"]'::jsonb,$4,$5,'active')",
        season,
        tenant,
        field,
        CULTIVAR,
        sowing_date,
    )
    return Season(tenant, field, season, sowing_date, as_of)


async def _queue(admin, owner, claim, evidence, *, field=None, tenant=None):
    request = uuid4()
    await admin.execute(
        "INSERT INTO canonical_projection_requests "
        "(request_id, tenant_id, projection_type, field_id, season_id, canonical_payload, evidence_payload) "
        "VALUES ($1,$2,'phenology',$3,$4,$5::jsonb,$6::jsonb)",
        request,
        tenant or owner.tenant,
        field or owner.field,
        owner.season,
        json.dumps(claim),
        json.dumps(evidence),
    )
    return {
        "event_type": "agronomy.projection.requested",
        "event_id": str(uuid4()),
        "tenant_id": str(tenant or owner.tenant),
        "payload": {"request_id": str(request)},
    }


async def _request(admin, envelope):
    return await admin.fetchrow(
        "SELECT status, error_code, result_event_id, processed_at FROM canonical_projection_requests "
        "WHERE request_id=$1",
        UUID(envelope["payload"]["request_id"]),
    )


async def _counts(conn, owner):
    return tuple(
        await conn.fetchrow(
            "SELECT (SELECT count(*) FROM phenology_observations WHERE field_id=$1), "
            "(SELECT count(*) FROM canonical_phenology_states WHERE field_id=$1), "
            "(SELECT count(*) FROM events WHERE entity_id=$1 AND event_type=$2), "
            "(SELECT count(*) FROM event_outbox o JOIN events e USING (event_id) "
            "WHERE e.entity_id=$1 AND e.event_type=$2)",
            owner.field,
            PROJECTED,
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "claimed_truth",
        "queue_field",
        "season_tenant",
        "sowing_date",
        "cultivar",
        "crop",
        "secondary_crop",
        "unverified_gdd",
        "future_state",
    ],
)
async def test_worker_rejects_projection_outside_owner_truth(projection_db, failure):
    admin, pool = projection_db
    owner = await _seed(admin)
    tenant = uuid4() if failure == "season_tenant" else owner.tenant
    overrides = {"tenant_id": str(tenant)}
    if failure == "sowing_date":
        overrides["sowing_date"] = owner.sowing_date - timedelta(days=1)
    if failure == "cultivar":
        overrides["cultivar_id"] = "unowned-cultivar"
    if failure == "crop":
        overrides["crop"] = "maize"
    if failure == "secondary_crop":
        await admin.execute(
            "UPDATE seasons SET crops=$2::jsonb WHERE season_id=$1",
            owner.season,
            json.dumps(["wheat", "barley"]),
        )
        overrides["crop"] = "barley"
    if failure == "unverified_gdd":
        overrides["accumulated_gdd"] = 430
    if failure == "future_state":
        overrides["as_of"] = owner.as_of + timedelta(days=1)
    claim = state_payload(owner.state(**overrides))
    if failure == "claimed_truth":
        claim.update(status="observed", observed_stage="mid", canonical_stage="mid", confidence=1.0)

    envelope = await _queue(
        admin,
        owner,
        claim,
        [],
        field=f"bbch-{uuid4().hex}" if failure == "queue_field" else None,
        tenant=tenant,
    )
    result = await handle_envelope(pool, envelope)
    assert result["status"] == "rejected"
    request = await _request(admin, envelope)
    assert request["status"] == "failed"
    assert request["error_code"] == REJECTED
    assert request["result_event_id"] is None
    assert await _counts(admin, owner) == (0, 0, 0, 0)


def _observation(owner, stage, *, digit, days_ago):
    return PhenologyObservation(
        observation_id=f"{digit}-{uuid4().hex}",
        source="field_scout",
        stage=stage,
        observed_at=owner.as_of - timedelta(days=days_ago),
        confidence=0.9,
        evidence_digest=digit * 64,
        scope=owner.scope,
    )


def _evidence(observations):
    return [asdict(item) | {"observed_at": item.observed_at.isoformat()} for item in observations]


async def _scope(conn, tenant):
    await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stages", "status", "broad_stage"),
    [
        (("bbch:31", "bbch:31"), "predicted", None),
        (("development", "development", "bbch:31"), "observed", "development"),
        (("development", "mid", "bbch:31"), "blocked", None),
    ],
)
async def test_worker_stores_scoped_evidence_and_one_transactional_outbox(
    projection_db, stages, status, broad_stage
):
    admin, pool = projection_db
    owner = await _seed(admin)
    observations = [
        _observation(owner, stage, digit=str(index), days_ago=index)
        for index, stage in enumerate(stages, start=1)
    ]
    state = owner.state(observations=observations)
    assert state.status == status
    assert state.observed_stage == broad_stage
    if status == "predicted":
        assert state.canonical_stage == owner.state().canonical_stage
        assert state.confidence == owner.state().confidence
    else:
        assert state.canonical_stage == broad_stage
    if status == "blocked":
        assert state.confidence is None
        assert "CONFLICTING_HIGH_CONFIDENCE_OBSERVATIONS" in state.limitations

    claim, evidence = state_payload(state), _evidence(observations)
    envelope = await _queue(admin, owner, claim, evidence)
    result = await handle_envelope(pool, envelope)
    assert result["status"] == "processed"
    assert result["inserted"] is True
    event_id = UUID(result["event_id"])
    request = await _request(admin, envelope)
    assert request["status"] == "processed"
    assert request["result_event_id"] == event_id
    assert request["error_code"] is None

    for tenant, expected_counts in (
        (uuid4(), (0, 0, 0, 0)),
        (owner.tenant, (len(observations), 1, 1, 1)),
    ):
        async with pool.acquire() as app, app.transaction():
            await _scope(app, tenant)
            assert await _counts(app, owner) == expected_counts
            current = await load_phenology_state(app, field_id=owner.field, season_id=owner.season)
            assert current == (state if tenant == owner.tenant else None)
            assert (
                await load_phenology_state(
                    app,
                    field_id=owner.field,
                    season_id=owner.season,
                    as_of=owner.as_of + timedelta(days=22),
                )
                is None
            )

    rows = await admin.fetch(
        "SELECT observation_id,stage,evidence_digest,tenant_id,field_id,season_id,crop_id,cultivar_id "
        "FROM phenology_observations WHERE field_id=$1",
        owner.field,
    )
    assert {row["observation_id"]: (row["stage"], row["evidence_digest"]) for row in rows} == {
        item.observation_id: (item.stage, item.evidence_digest) for item in observations
    }
    assert {tuple(row)[3:] for row in rows} == {
        (owner.tenant, owner.field, owner.season, "wheat", CULTIVAR)
    }
    assert set(state.evidence_digests) == {item.evidence_digest for item in observations}
    for observation in observations:
        if observation.stage.startswith("bbch:"):
            assert f"BBCH_OBSERVATION_RETAINED:{observation.observation_id}" in state.limitations

    outbox = await admin.fetchrow(
        "SELECT e.payload, e.tenant_id, o.nats_subject, o.aggregate_key FROM event_outbox o "
        "JOIN events e USING(event_id) WHERE e.event_id=$1",
        event_id,
    )
    assert outbox is not None
    assert outbox["tenant_id"] == owner.tenant
    assert outbox["nats_subject"] == f"sahool.events.{PROJECTED}"
    assert outbox["aggregate_key"] == f"{owner.tenant}:field:{owner.field}"
    assert json.loads(outbox["payload"]) == {
        "field_id": owner.field,
        "season_id": owner.season,
        "state_digest": state.state_digest,
        "projection": "agronomy.phenology",
        "projection_contract": CONTRACT,
    }

    replay = await handle_envelope(pool, envelope)
    assert replay == {"status": "already_processed", "event_id": str(event_id)}
    duplicate = await _queue(admin, owner, claim, list(reversed(evidence)))
    repeated = await handle_envelope(pool, duplicate)
    assert repeated == {"status": "processed", "inserted": False, "event_id": str(event_id)}
    assert (await _request(admin, duplicate))["result_event_id"] == event_id
    assert await _counts(admin, owner) == (len(observations), 1, 1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope_change", ["tenant_id", "field_id", "season_id", "crop_id", "cultivar_id", "missing"]
)
async def test_worker_rejects_mismatched_evidence_scope(projection_db, scope_change):
    admin, pool = projection_db
    owner = await _seed(admin)
    observation = _observation(owner, "bbch:31", digit="a", days_ago=1)
    claim = state_payload(owner.state(observations=[observation]))
    evidence = _evidence([observation])
    if scope_change == "missing":
        evidence[0].pop("scope")
    else:
        evidence[0]["scope"][scope_change] = str(uuid4())
    envelope = await _queue(admin, owner, claim, evidence)
    result = await handle_envelope(pool, envelope)
    assert result["status"] == "rejected"
    assert (await _request(admin, envelope))["status"] == "failed"
    assert await _counts(admin, owner) == (0, 0, 0, 0)


@pytest.mark.asyncio
async def test_conflicting_observation_id_cannot_partially_commit_projection(projection_db):
    admin, pool = projection_db
    owner = await _seed(admin)
    original = _observation(owner, "development", digit="b", days_ago=1)
    initial = await _queue(
        admin, owner, state_payload(owner.state(observations=[original])), _evidence([original])
    )
    assert (await handle_envelope(pool, initial))["inserted"] is True

    new = _observation(owner, "bbch:31", digit="a", days_ago=1)
    conflicting = replace(original, stage="mid", evidence_digest="c" * 64)
    observations = [new, conflicting]
    subsequent = owner.state(observations=observations, as_of=owner.as_of + timedelta(minutes=1))
    envelope = await _queue(admin, owner, state_payload(subsequent), _evidence(observations))
    result = await handle_envelope(pool, envelope)
    assert result["status"] == "rejected"
    request = await _request(admin, envelope)
    assert request["status"] == "failed"
    assert request["error_code"] == REJECTED
    assert request["result_event_id"] is None
    assert await _counts(admin, owner) == (1, 1, 1, 1)
    retained = await admin.fetchrow(
        "SELECT stage, evidence_digest FROM phenology_observations "
        "WHERE tenant_id=$1 AND observation_id=$2",
        owner.tenant,
        original.observation_id,
    )
    assert tuple(retained) == (original.stage, original.evidence_digest)


@pytest.mark.asyncio
async def test_worker_records_malformed_phenology_claim_as_terminal_failure(projection_db):
    admin, pool = projection_db
    owner = await _seed(admin)
    envelope = await _queue(admin, owner, "malformed canonical claim", [])
    result = await handle_envelope(pool, envelope)
    assert result == {"status": "rejected", "inserted": False, "reason": REJECTED}
    request = await _request(admin, envelope)
    assert request["status"] == "failed"
    assert request["error_code"] == REJECTED
    assert request["result_event_id"] is None
    assert await _counts(admin, owner) == (0, 0, 0, 0)
    assert request["processed_at"] is not None
    assert await handle_envelope(pool, envelope) == result
    assert await _request(admin, envelope) == request


@pytest.mark.asyncio
async def test_a_refused_nutrient_claim_says_its_problems_again_when_it_comes_again(projection_db):
    admin, pool = projection_db
    envelope = await _queue(admin, await _seed(admin), {"as_of": "no time"}, [])
    await admin.execute(
        "UPDATE canonical_projection_requests SET projection_type='nutrient' WHERE request_id=$1",
        UUID(envelope["payload"]["request_id"]),
    )
    problems = ["MALFORMED_NUTRIENT_PAYLOAD"]
    for _ in range(2):
        result = await handle_envelope(pool, envelope)
        assert result == {"status": "rejected", "inserted": False, "problems": problems}
        request = await _request(admin, envelope)
        assert (request["status"], request["error_code"]) == (
            "failed",
            "INCONSISTENT_NUTRIENT_LEDGER",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("retained_count", [0, 1])
async def test_worker_cannot_omit_existing_evidence_to_clear_conflict(
    projection_db, retained_count
):
    admin, pool = projection_db
    owner = await _seed(admin)
    observations = [
        _observation(owner, "development", digit="a", days_ago=1),
        _observation(owner, "mid", digit="b", days_ago=2),
    ]
    blocked = owner.state(observations=observations)
    assert blocked.status == "blocked"
    initial = await _queue(admin, owner, state_payload(blocked), _evidence(observations))
    initial_result = await handle_envelope(pool, initial)
    assert initial_result["inserted"] is True

    retained = observations[:retained_count]
    proposed = owner.state(observations=retained, as_of=owner.as_of + timedelta(minutes=1))
    assert proposed.status in {"observed", "predicted"}
    later = await _queue(admin, owner, state_payload(proposed), _evidence(retained))
    result = await handle_envelope(pool, later)
    assert result == {"status": "rejected", "inserted": False, "reason": REJECTED}
    assert (await _request(admin, later))["result_event_id"] is None
    assert await _counts(admin, owner) == (2, 1, 1, 1)

    async with pool.acquire() as app, app.transaction():
        await _scope(app, owner.tenant)
        assert (
            await load_phenology_state(app, field_id=owner.field, season_id=owner.season) == blocked
        )

    complete = owner.state(observations=observations, as_of=proposed.as_of)
    assert complete.status == "blocked"
    corrected = await _queue(admin, owner, state_payload(complete), _evidence(observations))
    assert (await handle_envelope(pool, corrected))["inserted"] is True
    assert await _counts(admin, owner) == (2, 2, 2, 2)


@pytest.mark.asyncio
async def test_worker_serializes_competing_partial_projections_for_one_season(projection_db):
    admin, pool = projection_db
    owner = await _seed(admin)
    observations = [
        _observation(owner, "development", digit="a", days_ago=1),
        _observation(owner, "mid", digit="b", days_ago=2),
    ]
    envelopes = []
    for offset, observation in enumerate(observations):
        claim = owner.state(
            observations=[observation], as_of=owner.as_of + timedelta(minutes=offset)
        )
        envelopes.append(await _queue(admin, owner, state_payload(claim), _evidence([observation])))

    async with pool.acquire() as first, pool.acquire() as second:
        worker_pids = [first.get_server_pid(), second.get_server_pid()]

    tasks = []
    try:
        async with admin.transaction():
            await admin.fetchval(
                "SELECT season_id FROM seasons WHERE season_id=$1 FOR UPDATE", owner.season
            )
            tasks = [asyncio.create_task(handle_envelope(pool, envelope)) for envelope in envelopes]
            async with asyncio.timeout(10):
                while await admin.fetchval(
                    "SELECT count(*) FROM unnest($1::int[]) AS worker(pid) "
                    "WHERE cardinality(pg_blocking_pids(worker.pid)) > 0",
                    worker_pids,
                ) != len(tasks):
                    await asyncio.sleep(0.025)
        async with asyncio.timeout(10):
            results = await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    assert sorted(result["status"] for result in results) == ["processed", "rejected"]
    assert sum(result["inserted"] for result in results) == 1
    assert await _counts(admin, owner) == (1, 1, 1, 1)


@pytest.mark.asyncio
async def test_worker_current_read_does_not_promote_legacy_snapshot_without_receipt(projection_db):
    admin, pool = projection_db
    owner = await _seed(admin)
    legacy = owner.state()
    async with pool.acquire() as app, app.transaction():
        await _scope(app, owner.tenant)
        assert await persist_phenology_state(app, legacy) is True
        event_id = await app.fetchval(
            "SELECT emit_event($1::text, 'field', $2::text, $3::uuid, $4::jsonb)",
            PROJECTED,
            owner.field,
            owner.tenant,
            json.dumps(
                {
                    "field_id": owner.field,
                    "season_id": owner.season,
                    "state_digest": legacy.state_digest,
                    "projection": "agronomy.phenology",
                }
            ),
        )
        assert event_id is not None

    async with pool.acquire() as app, app.transaction():
        await _scope(app, owner.tenant)
        assert await load_phenology_state(app, field_id=owner.field, season_id=owner.season) is None
        assert await _counts(app, owner) == (0, 1, 1, 1)


@pytest.mark.asyncio
async def test_backdated_observation_withholds_the_previously_current_projection(projection_db):
    admin, pool = projection_db
    owner = await _seed(admin)
    recent = _observation(owner, "development", digit="a", days_ago=1)
    backdated = _observation(owner, "mid", digit="b", days_ago=3)
    current = owner.state(observations=[recent])
    current_request = await _queue(admin, owner, state_payload(current), _evidence([recent]))
    assert (await handle_envelope(pool, current_request))["inserted"] is True

    async with pool.acquire() as app, app.transaction():
        await _scope(app, owner.tenant)
        assert (
            await load_phenology_state(app, field_id=owner.field, season_id=owner.season) == current
        )

    archival = owner.state(observations=[backdated], as_of=owner.as_of - timedelta(days=2))
    archival_request = await _queue(admin, owner, state_payload(archival), _evidence([backdated]))
    assert (await handle_envelope(pool, archival_request))["inserted"] is True

    async with pool.acquire() as app, app.transaction():
        await _scope(app, owner.tenant)
        assert await load_phenology_state(app, field_id=owner.field, season_id=owner.season) is None
        assert await _counts(app, owner) == (2, 2, 2, 2)

    corrected = owner.state(
        observations=[recent, backdated], as_of=owner.as_of + timedelta(minutes=1)
    )
    assert corrected.status == "blocked"
    corrected_request = await _queue(
        admin, owner, state_payload(corrected), _evidence([recent, backdated])
    )
    assert (await handle_envelope(pool, corrected_request))["inserted"] is True
    async with pool.acquire() as app, app.transaction():
        await _scope(app, owner.tenant)
        assert (
            await load_phenology_state(app, field_id=owner.field, season_id=owner.season)
            == corrected
        )


async def _read(pool, owner, **kwargs):
    async with pool.acquire() as app, app.transaction():
        await _scope(app, owner.tenant)
        return await load_phenology_state(
            app, field_id=owner.field, season_id=owner.season, **kwargs
        )


async def _project(admin, pool, owner, state, evidence=(), **queue):
    envelope = await _queue(admin, owner, state_payload(state), evidence or [], **queue)
    return envelope, await handle_envelope(pool, envelope)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("sowing_date", timedelta(days=-3)),
        ("cultivar", "another"),
        ("crops", '["barley"]'),
        ("status", "planned"),
    ],
)
async def test_a_season_corrected_after_the_projection_withholds_it(projection_db, column, value):
    admin, pool = projection_db
    owner = await _seed(admin)
    state = owner.state()
    assert (await _project(admin, pool, owner, state))[1]["inserted"] is True
    assert await _read(pool, owner) == state
    if isinstance(value, timedelta):
        value = owner.sowing_date + value
    cast = "::jsonb" if column == "crops" else ""
    await admin.execute(
        f"UPDATE seasons SET {column}=$2{cast} WHERE season_id=$1", owner.season, value
    )
    assert await _read(pool, owner) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "ended_days_ago", "accepted"),
    [
        ("planned", None, False),
        # A running season outlives its planned end until its harvest is recorded.
        ("active", 3, True),
        ("closed", 3, False),
        ("closed", -3, True),
    ],
)
async def test_the_state_belongs_to_a_season_that_was_growing(
    projection_db, status, ended_days_ago, accepted
):
    admin, pool = projection_db
    owner = await _seed(admin)
    end = None if ended_days_ago is None else owner.as_of.date() - timedelta(days=ended_days_ago)
    await admin.execute(
        "UPDATE seasons SET status=$2, season_end=$3 WHERE season_id=$1", owner.season, status, end
    )
    _, result = await _project(admin, pool, owner, owner.state())
    assert result["status"] == ("processed" if accepted else "rejected")
    assert (await _read(pool, owner) is not None) is accepted


@pytest.mark.asyncio
async def test_a_projection_never_holds_the_season_while_the_field_is_being_deleted(projection_db):
    """Deletion locks the field, then its seasons: in the other order each waits for the other."""
    admin, pool = projection_db
    owner = await _seed(admin)
    envelope = await _queue(admin, owner, state_payload(owner.state()), [])
    deletion = admin.transaction()
    await deletion.start()
    worker = None
    try:
        me = await admin.fetchval("SELECT pg_backend_pid()")
        await admin.execute("SELECT 1 FROM fields WHERE field_id=$1 FOR UPDATE", owner.field)
        worker = asyncio.create_task(handle_envelope(pool, envelope))
        for _ in range(200):
            if await admin.fetchval(
                "SELECT count(*) FROM pg_locks WHERE NOT granted AND $1 = ANY(pg_blocking_pids(pid))",
                me,
            ):
                break
            await asyncio.sleep(0.02)
        else:
            pytest.fail("the worker never waited for the field")
        await admin.execute("SET LOCAL lock_timeout = '2s'")
        assert await admin.fetchval(
            "SELECT 1 FROM seasons WHERE season_id=$1 FOR UPDATE", owner.season
        )
    finally:
        await deletion.rollback()
        if worker is not None:
            result = await asyncio.wait_for(worker, 10)
    assert result["status"] == "processed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "held",
    [
        "fields WHERE field_id=$1 FOR UPDATE",
        "seasons WHERE field_id=$1 FOR UPDATE",
        # Who reads the season to act on it is not overtaken by a new stage either.
        "seasons WHERE field_id=$1 FOR SHARE",
    ],
)
async def test_a_projection_waits_a_short_time_and_is_asked_again(projection_db, held):
    """A lock held for long costs the worker no connection, and the request is not refused."""
    from api.idempotency import LOCK_WAIT_S, WriteInProgress

    admin, pool = projection_db
    owner = await _seed(admin)
    envelope = await _queue(admin, owner, state_payload(owner.state()), [])
    holder = admin.transaction()
    await holder.start()
    try:
        await admin.execute("SELECT 1 FROM " + held, owner.field)
        with pytest.raises(WriteInProgress):
            await asyncio.wait_for(handle_envelope(pool, envelope), LOCK_WAIT_S + 5)
    finally:
        await holder.rollback()
    assert await _counts(admin, owner) == (0, 0, 0, 0)
    assert (await handle_envelope(pool, envelope))["status"] == "processed"
    async with pool.acquire() as conn:
        assert await conn.fetchval("SHOW lock_timeout") == "0"


@pytest.mark.asyncio
async def test_a_claim_cannot_be_dated_after_its_request_was_received(projection_db):
    admin, pool = projection_db
    owner = await _seed(admin)
    envelope = await _queue(admin, owner, state_payload(owner.state()), [])
    await admin.execute(
        "UPDATE canonical_projection_requests SET created_at=$2 WHERE request_id=$1",
        UUID(envelope["payload"]["request_id"]),
        owner.as_of - timedelta(minutes=1),
    )
    assert (await handle_envelope(pool, envelope))["status"] == "rejected"
    assert await _counts(admin, owner) == (0, 0, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_change", [None, "field_id", "season_id", "missing"])
async def test_remote_sensing_evidence_is_bound_to_the_season_too(projection_db, scope_change):
    admin, pool = projection_db
    owner = await _seed(admin)
    remote = RemoteSensingStageEvidence(
        owner.state().canonical_stage, owner.as_of - timedelta(days=1), 0.9, "d" * 64, owner.scope
    )
    evidence = _evidence([remote])[0]
    if scope_change == "missing":
        evidence.pop("scope")
    elif scope_change:
        evidence["scope"][scope_change] = str(uuid4())
    _, result = await _project(
        admin,
        pool,
        owner,
        owner.state(remote_sensing=remote),
        {"observations": [], "remote_sensing": evidence},
    )
    assert result["status"] == ("rejected" if scope_change else "processed")


@pytest.mark.asyncio
async def test_a_request_of_another_tenant_is_not_carried_out_for_the_event_s_tenant(projection_db):
    """The worker's row policy hides it; the check behind it is asked without the policy."""
    from workers.canonical_execution_learning_worker import _process_projection_request

    admin, _pool = projection_db
    owner = await _seed(admin)
    envelope = await _queue(admin, owner, state_payload(owner.state()), [])
    request = envelope["payload"]["request_id"]
    async with admin.transaction():
        result = await _process_projection_request(
            admin, request_id=request, tenant_id=str(uuid4())
        )
    assert result["status"] == "rejected"
    assert await _counts(admin, owner) == (0, 0, 0, 0)


@pytest.mark.asyncio
async def test_an_old_capture_cannot_return_under_a_new_name_and_date(projection_db):
    admin, pool = projection_db
    owner = await _seed(admin)
    old = _observation(owner, "development", digit="a", days_ago=30)
    past = owner.state(observations=[old], as_of=owner.as_of - timedelta(days=29))
    assert (await _project(admin, pool, owner, past, _evidence([old])))[1]["inserted"] is True
    renamed = replace(
        old, observation_id=f"new-{uuid4().hex}", observed_at=owner.as_of - timedelta(days=1)
    )
    again = owner.state(observations=[renamed])
    assert again.status == "observed"
    _, result = await _project(admin, pool, owner, again, _evidence([renamed]))
    assert result["status"] == "rejected"
    assert await _counts(admin, owner) == (1, 1, 1, 1)


@pytest.mark.asyncio
async def test_an_observed_stage_ends_with_its_observation_not_with_the_projection(projection_db):
    admin, pool = projection_db
    owner = await _seed(admin)
    seen = _observation(owner, "development", digit="a", days_ago=15)
    state = owner.state(observations=[seen])
    assert state.status == "observed"
    assert (await _project(admin, pool, owner, state, _evidence([seen])))[1]["inserted"] is True
    assert await _read(pool, owner, as_of=owner.as_of + timedelta(days=5)) == state
    # Seven days on the projection is a week old, and what was seen is 22 days old.
    assert await _read(pool, owner, as_of=owner.as_of + timedelta(days=7)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["field_phenology", "field_stage_actions"])
async def test_a_request_across_midnight_reads_one_day(projection_db, monkeypatch, route):
    """The stage, the weather and ``as_of`` of one answer belong to the day the request began on."""
    from api import field_season_projection, platform_runtime
    from api.routers import phenology

    admin, pool = projection_db
    owner = await _seed(admin)
    # Not the day of the test run: a second look at the real clock has to show.
    began = owner.as_of.date() - timedelta(days=9)
    ticks = iter([datetime(began.year, began.month, began.day, 23, 59, 59, tzinfo=UTC)])

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(ticks, datetime.combine(began + timedelta(days=1), datetime.min.time(), tz))

    asked, shaped = [], []

    async def weather(**kwargs):
        asked.append((kwargs["as_of"], kwargs["today"]))

    def shape(_crop, sowing_date, *, today=None, weather=None):
        shaped.append((sowing_date, today))
        return {}

    seen = []
    active_season, wheat_observations = phenology._active_season, phenology._wheat_observations

    async def slow_season(conn, field_id):
        # Midnight passes while the database answers, so a day read after it is the wrong one.
        found = await active_season(conn, field_id)
        next(ticks, None)
        return found

    async def observations(conn, tenant, field_id, season, now):
        seen.append(now.date())
        return await wheat_observations(conn, tenant, field_id, season, now)

    monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
    monkeypatch.setattr(phenology, "datetime", Clock)
    monkeypatch.setattr(phenology, "_active_season", slow_season)
    monkeypatch.setattr(phenology, "_wheat_observations", observations)
    monkeypatch.setattr(phenology, "_shape_phenology", shape)
    monkeypatch.setattr(phenology, "_shape_stage_actions", shape)
    monkeypatch.setattr(field_season_projection, "gather_season_weather_inputs", weather)
    user = SimpleNamespace(tenant_id=owner.tenant, user_id="reader", role="viewer")

    out = await getattr(phenology, route)(owner.field, user)

    assert asked == [(began, began)]
    assert shaped == [(owner.sowing_date, began)]
    assert seen == ([began] if "bbch_observations" in out else [])
    assert out.get("as_of", began.isoformat()) == began.isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["agronomist", "field_scout", "farmer", "sensor", "calendar"])
async def test_p1_is_reserved_for_a_qualified_agronomist_observation(projection_db, source):
    from api.persisted_canonical_repositories import load_agronomic_context
    from api.recommendation_context_loader import read_field_inputs
    from api.recommendation_evidence import read_evidence
    from core.canonical_schemas import UserRole, UserSchema

    admin, pool = projection_db
    owner = await _seed(admin)
    item = _observation(owner, "development", digit="a", days_ago=1)
    observations = [] if source == "calendar" else [replace(item, source=source)]
    current = owner.state(observations=observations)
    request = await _queue(admin, owner, state_payload(current), _evidence(observations))
    assert (await handle_envelope(pool, request))["inserted"] is True
    actor = UserSchema(str(uuid4()), str(owner.tenant), UserRole.OWNER, "owner")
    async with pool.acquire() as app, app.transaction():
        await _scope(app, owner.tenant)
        inputs = await read_field_inputs(app, actor, owner.field)
        stored = await load_agronomic_context(app, field_id=owner.field)
        assert stored["phenology"] == current
        validation, context = await read_evidence(
            app, inputs, stored, "wheat", datetime.now(UTC), indicators={}, district_id=None
        )
        assert context["stage_source"] == ("predicted" if source == "calendar" else "observed")
        if source == "agronomist":
            assert context["observations"]["P1"] == item.observation_id
            assert "P1" not in validation["activatable_fallbacks"]
        else:
            assert "P1" in validation["missing_supported"]
            assert "P1" not in context["observations"]
