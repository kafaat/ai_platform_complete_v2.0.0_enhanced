"""A disposable PostgreSQL, and a private JetStream that this file starts (``NATS_SERVER_BIN``).

Without them the cases skip, unless ``PROJECTION_COMMAND_CERTIFICATION_REQUIRED=1``: then they fail."""

import json
import os
import shutil
from uuid import uuid4

import pytest

from tests_v9.test_water_source_assignment_journey_live_pg import _bound, _run, _sample, post_sample

pytestmark = pytest.mark.integration
NATS_BIN = os.getenv("NATS_SERVER_BIN") or shutil.which("nats-server")
if os.getenv("PROJECTION_COMMAND_CERTIFICATION_REQUIRED") == "1":
    absent = [n for n in ("TEST_DATABASE_ADMIN_URL", "TEST_DATABASE_URL") if not os.getenv(n)]
    if absent or not NATS_BIN:
        raise RuntimeError(f"the projection proof needs {absent or 'NATS_SERVER_BIN'}")


async def _season(db, field):
    season = uuid4().hex
    await db.execute(
        "INSERT INTO seasons(season_id,tenant_id,field_id,crops,sowing_date) "
        "SELECT $1,tenant_id,field_id,'[\"wheat\"]',current_date-2 FROM fields WHERE field_id=$2",
        season,
        field,
    )
    return season


async def _record(client, db, field, actor, *, seed_season=True):
    if seed_season:
        await _season(db, field)
    url, params, _ = await _bound(client, field)
    sample = await post_sample(client, url, params, _sample())
    assert sample.status_code == 201 and "projection" not in sample.json()
    actor[:] = [0, 1, "manager"]
    approve = {"approves_sample_id": sample.json()["sample_id"]}
    key = uuid4().hex
    saved = await post_sample(client, url, params, approve, key)
    assert saved.status_code == 201, saved.text
    assert (await post_sample(client, url, params, approve, key)).json() == saved.json()
    return saved.json()["projection"]


async def _read(db, projection):
    from api.event_bus import outbox_envelope

    (row,) = await db.fetch(
        "SELECT e.*,o.nats_subject FROM event_outbox o JOIN events e USING(event_id) "
        "WHERE e.event_id=$1 AND o.status='pending'",
        projection["event_id"],
    )
    # A projection replay key belongs in the payload. It has no originating
    # commands row, so the immutable event must never reference it as a command.
    assert row["command_id"] is None
    envelope = outbox_envelope(row)
    assert envelope["payload"] == {"request_id": projection["request_id"]}
    return row["nats_subject"], envelope


def test_f01_second_signature_commit_without_ack_and_restart(monkeypatch, tmp_path):
    if not NATS_BIN:
        pytest.skip("no nats-server (NATS_SERVER_BIN)")
    # Outside the event loop: that module asks its database when it is imported.
    from tests_v9.test_nats_outbox_staging_enablement_live import _Broker

    monkeypatch.setenv("SAHOOL_WATER_QUALITY_PROJECTIONS", "1")

    async def case(client, db, fields, actor):
        from api.event_bus import outbox_headers
        from api.platform_runtime import get_pool
        from nats.js.api import ConsumerConfig
        from workers.canonical_execution_learning_worker import handle_envelope

        import nats

        field = fields[0]
        projection = await _record(client, db, field, actor)
        subject, envelope = await _read(db, projection)
        broker = _Broker(tmp_path)
        nc = None
        try:
            await broker.ready()
            nc = await nats.connect(broker.url, max_reconnect_attempts=0, connect_timeout=3)
            stream = "F01_" + uuid4().hex
            js = nc.jetstream()
            await js.add_stream(name=stream, subjects=[subject])
            sub = await js.pull_subscribe(
                subject, durable=stream, stream=stream, config=ConsumerConfig(ack_wait=0.8)
            )
            await js.publish(
                subject, json.dumps(envelope).encode(), headers=outbox_headers(envelope)
            )
            (msg,) = await sub.fetch(1, timeout=3)
            result = await handle_envelope(get_pool(), json.loads(msg.data))
            assert result["status"] == "processed" and result["event_id"]
            await sub.unsubscribe()  # simulate death between COMMIT and ACK
            sub = await js.pull_subscribe(subject, durable=stream, stream=stream)
            (retry,) = await sub.fetch(1, timeout=4)
            assert retry.metadata.num_delivered >= 2
            assert await handle_envelope(get_pool(), json.loads(retry.data)) == {
                "status": "already_processed",
                "event_id": result["event_id"],
            }
            await retry.ack_sync()
            (row,) = await db.fetch(
                "SELECT r.status,r.result_event_id,e.event_type,s.operational_recommendation_allowed "
                "FROM canonical_projection_requests r JOIN events e ON e.event_id=r.result_event_id "
                "JOIN event_outbox o USING(event_id) JOIN canonical_salinity_states s "
                "ON s.tenant_id=r.tenant_id AND s.field_id=r.field_id AND s.season_id=r.season_id "
                "WHERE r.field_id=$1",
                field,
            )
            assert (
                row["status"] == "processed" and str(row["result_event_id"]) == result["event_id"]
            )
            assert row["event_type"] == "agronomy.salinity.projected"
            assert row["operational_recommendation_allowed"] is False
            assert await db.fetchval("SELECT count(*) FROM events WHERE entity_id=$1", field) == 2
        finally:
            if nc:
                await nc.close()
            broker.stop()

    _run(case)


def test_f01_rejected_mismatched_claim_is_terminal(monkeypatch):
    monkeypatch.setenv("SAHOOL_WATER_QUALITY_PROJECTIONS", "1")

    async def case(client, db, fields, actor):
        from api.platform_runtime import get_pool
        from workers.canonical_execution_learning_worker import handle_envelope

        projection = await _record(client, db, fields[0], actor)
        _, envelope = await _read(db, projection)
        await db.execute(
            "UPDATE canonical_projection_requests SET season_id='another' WHERE request_id=$1",
            projection["request_id"],
        )
        for _ in range(2):
            result = await handle_envelope(get_pool(), envelope)
            assert result["reason"] == "SALINITY_PROJECTION_INVALID"
        row = await db.fetchrow(
            "SELECT * FROM canonical_projection_requests WHERE request_id=$1",
            projection["request_id"],
        )
        assert row["status"] == "failed" and row["error_code"] == result["reason"]
        assert row["processed_at"] and not row["result_event_id"]
        assert not await db.fetchval(
            "SELECT 1 FROM canonical_salinity_states WHERE field_id=$1", fields[0]
        )

    _run(case)


def test_f01_no_ambiguous_season_and_outbox_failure_rolls_back(monkeypatch):
    monkeypatch.setenv("SAHOOL_WATER_QUALITY_PROJECTIONS", "1")

    async def case(client, db, fields, actor):
        import asyncpg
        from api import persisted_canonical_repositories as repositories

        field = fields[0]
        result = await _record(client, db, field, actor, seed_season=False)
        assert result["reason"] == "single_active_season_required"
        assert not await db.fetchval(
            "SELECT 1 FROM canonical_projection_requests WHERE field_id=$1", field
        )
        await _season(db, field)
        # Production enforces at most one active season per field.
        with pytest.raises(asyncpg.UniqueViolationError) as duplicate:
            await _season(db, field)
        assert duplicate.value.constraint_name == "uq_seasons_one_active"
        actor[:] = [0, 0, "owner"]
        from tests_v9.test_water_source_assignment_journey_live_pg import view

        current = await view(client, field)
        sid = await db.fetchval(
            "SELECT water_source_id FROM field_irrigation_source_assignments "
            "WHERE field_id=$1 AND valid_to IS NULL",
            field,
        )
        url = f"/api/v1/irrigation/water-sources/{sid}/quality-samples"
        params = dict(field_id=field, assignment_revision=current["revision"])
        emit = repositories._EMIT_PROJECTION_SQL
        # Run the actual outbox insert with its six bindings, then fail in PostgreSQL.
        fail_after_emit = (
            f"WITH emitted(id) AS MATERIALIZED ({emit}) "
            "SELECT 1 / (length(id::text) - length(id::text)) FROM emitted"
        )
        monkeypatch.setattr(repositories, "_EMIT_PROJECTION_SQL", fail_after_emit)
        data = {**_sample(), "ec_ds_m": "0.7", "report_ref": "fresh"}
        pending = await post_sample(client, url, params, data)
        assert pending.json()["pending_second_approval"]
        actor[:] = [0, 1, "manager"]
        decision = {"approves_sample_id": pending.json()["sample_id"]}
        response = await post_sample(client, url, params, decision)
        assert response.status_code == 503, response.text
        assert not await db.fetchval(
            "SELECT 1 FROM canonical_projection_requests WHERE field_id=$1", field
        )
        assert (await view(client, field))["pending"][0]["sample_id"] == decision[
            "approves_sample_id"
        ]
        monkeypatch.setattr(repositories, "_EMIT_PROJECTION_SQL", emit)
        saved = await post_sample(client, url, params, decision)
        assert saved.json()["projection"]["request_id"]
        repeated = await post_sample(client, url, params, decision)
        assert repeated.json()["already_approved"]
        assert (
            await db.fetchval(
                "SELECT count(*) FROM canonical_projection_requests WHERE field_id=$1", field
            )
            == 1
        )

    _run(case)
