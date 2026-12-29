"""Platform feedback, weighed receipts and delivery retries against migrated PostgreSQL."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from live_connection import LiveConnection

pytestmark = [pytest.mark.integration, pytest.mark.security]


def _run(test, monkeypatch, *args):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("requires a migrated TEST_DATABASE_URL through v333")
    asyncpg = pytest.importorskip("asyncpg")
    platform = str(Path(__file__).resolve().parents[1] / "services/sahool-platform")
    if platform not in sys.path:
        monkeypatch.syspath_prepend(platform)
    monkeypatch.setenv("SAHOOL_DECISION_WRITE_MODE", "platform_sor")
    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "true")
    asyncio.run(_scenario(test, asyncpg, monkeypatch, *args))


async def _scenario(test, asyncpg, monkeypatch, *args):
    from api import harvest_models as harvest
    from api import platform_runtime
    from api.routers import harvest_traceability as lots
    from api.routers import recommendations as rec
    from core.canonical_schemas import UserRole, UserSchema

    conn = await asyncpg.connect(os.environ["TEST_DATABASE_URL"], timeout=5)
    transaction = conn.transaction()
    try:
        await transaction.start()
        if await conn.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
        ):
            role = f"binding_{uuid4().hex}"
            await conn.execute(
                f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
                f'GRANT USAGE ON SCHEMA public TO "{role}";'
                f'GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO "{role}";'
                f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
                f'SET LOCAL ROLE "{role}"'
            )
        tenant, farm, field, season = (str(uuid4()) for _ in range(4))
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        actor = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "owner")

        monkeypatch.setattr(platform_runtime, "_DB_POOL", LiveConnection(conn))
        for module in (lots, harvest):
            monkeypatch.setattr(module, "_emit_domain_event", AsyncMock())
        mirror = AsyncMock(return_value={})
        monkeypatch.setattr(rec, "_mirror_recommendation_outcome_to_service", mirror)
        today = datetime.now(UTC).date()
        await conn.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2::uuid,'current')",
            farm,
            tenant,
        )
        await conn.execute(
            """INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha,crop)
               VALUES($1,$2::uuid,$3,'wheat field',2,'wheat')""",
            field,
            tenant,
            farm,
        )
        await conn.execute(
            """INSERT INTO seasons(season_id,tenant_id,field_id,crops,sowing_date)
               VALUES($1,$2::uuid,$3,'["wheat"]',$4)""",
            season,
            tenant,
            field,
            today - timedelta(days=170),
        )

        async def issue(*, provenance=True, old_farm=None, delivered=True, key=None, advice=None):
            rid = key or uuid4().hex
            prov = (
                {"input_snapshot": {"canonical_agronomic_context": {"season_id": season}}}
                if provenance
                else {}
            )
            await conn.execute(
                """INSERT INTO recommendations(tenant_id,rec_id,farm_id,field_id,crop,delivered,
                   recommendation,issued_at,provenance)
                   VALUES($1::uuid,$2,$3,$4,'wheat',$5,$7::jsonb,
                          now()-interval '150 days',$6::jsonb)""",
                tenant,
                rid,
                old_farm or farm,
                field,
                delivered,
                json.dumps(prov),
                json.dumps(advice or {"predicted_yield_t_ha": 4}),
            )
            return rid

        async def existing(rid, *, actual=None, matured=False, sid=season, owner=farm):
            return await conn.fetchval(
                """INSERT INTO recommendation_outcomes(tenant_id,recommendation_id,field_id,
                   farm_id,season_id,crop,predicted_yield_t_ha,actual_yield_t_ha,matured_within_lag,accepted)
                   VALUES($1::uuid,$2,$3,$4,$5,'wheat',4,$6,$7,true) RETURNING outcome_id""",
                tenant,
                rid,
                field,
                owner,
                sid,
                actual,
                matured,
            )

        async def post(rid, user=actor, **extra):
            req = rec.OutcomeRecordRequest(
                field_id=field, crop="wheat", recommendation_id=rid, **extra
            )
            return await rec.record_recommendation_outcome(req, idem=None, user=user)

        async def stored(oid):
            return await conn.fetchrow(
                "SELECT * FROM recommendation_outcomes WHERE outcome_id=$1", oid
            )

        ctx = SimpleNamespace(
            db=conn,
            tenant=tenant,
            field=field,
            season=season,
            farm=farm,
            user=actor,
            today=today,
            issue=issue,
            existing=existing,
            post=post,
            stored=stored,
            mirror=mirror,
            patch=monkeypatch,
            driver=asyncpg,
        )
        await test(ctx, *args)
    finally:
        await transaction.rollback()
        await conn.close()


@pytest.mark.parametrize(
    "reason",
    ["missing_sowing", "before_sowing", "empty_crops", "another_crop", "old_farm", "unsaved"],
)
def test_tap_without_season_keeps_unverifiable_feedback_out_of_learning(monkeypatch, reason):
    _run(_unbound, monkeypatch, reason)


async def _unbound(x, reason):
    rid = (
        uuid4().hex
        if reason == "unsaved"
        else await x.issue(old_farm="previous" if reason == "old_farm" else None)
    )
    if reason in ("missing_sowing", "before_sowing"):
        await x.db.execute(
            "UPDATE seasons SET sowing_date=$1 WHERE season_id=$2",
            None if reason == "missing_sowing" else x.today,
            x.season,
        )
    elif reason in ("empty_crops", "another_crop"):
        await x.db.execute(
            "UPDATE seasons SET crops=$1::jsonb WHERE season_id=$2",
            "[]" if reason == "empty_crops" else '["barley"]',
            x.season,
        )
    result = await x.post(rid, accepted=True)
    observed = await x.post(rid, actual_yield_t_ha=4.2)
    assert observed["outcome_id"] == result["outcome_id"]
    row = await x.stored(result["outcome_id"])
    assert (
        row["season_id"] is None and row["accepted"] and row["actual_yield_t_ha"] == Decimal("4.2")
    )
    assert row["predicted_yield_t_ha"] is None and not row["matured_within_lag"]
    assert x.mirror.await_args.args[0]["season_id"] is None


@pytest.mark.parametrize("echo", [False, True])
@pytest.mark.parametrize("change", ["farm", "season"])
def test_yield_reported_after_the_field_changed_completes_the_tap(monkeypatch, change, echo):
    _run(_changed, monkeypatch, change, echo)


async def _changed(x, change, echo):
    rid = await x.issue()
    tap = await x.post(rid, accepted=True)
    assert (await x.stored(tap["outcome_id"]))["season_id"] == x.season
    if change == "farm":
        moved = uuid4().hex
        await x.db.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2::uuid,'new')", moved, x.tenant
        )
        await x.db.execute("UPDATE fields SET farm_id=$1 WHERE field_id=$2", moved, x.field)
        from core.canonical_schemas import UserRole, UserSchema
        from fastapi import HTTPException

        manager = UserSchema(str(uuid4()), x.tenant, UserRole.MANAGER, "manager")
        manager.farm_scope_loaded, manager.farm_ids_access = True, [moved]
        with pytest.raises(HTTPException) as exc:
            await x.post(rid, actual_yield_t_ha=4.2, user=manager)
        assert exc.value.status_code == 403
    else:
        await x.db.execute("UPDATE seasons SET crops='[\"barley\"]' WHERE season_id=$1", x.season)
    claims = {"season_id": x.season, "farm_id": x.farm} if echo else {}
    done = await x.post(rid, actual_yield_t_ha=4.2, **claims)
    row = await x.stored(tap["outcome_id"])
    assert done["outcome_id"] == tap["outcome_id"] and done["completed_pending"]
    # The row keeps the farm it was made for, and is never a training sample.
    assert row["farm_id"] == x.farm and row["accepted"]
    assert row["actual_yield_t_ha"] == Decimal("4.2") and not row["matured_within_lag"]
    assert row["season_id"] is None and row["predicted_yield_t_ha"] is None
    assert x.mirror.await_args.args[0]["metadata"]["farm_id"] == x.farm


def test_a_field_without_a_farm_keeps_its_report(monkeypatch):
    _run(_farmless, monkeypatch)


async def _farmless(x):
    await x.db.execute("UPDATE fields SET farm_id=NULL WHERE field_id=$1", x.field)
    for rid in (None, uuid4().hex):
        result = await x.post(rid, actual_yield_t_ha=3.0, farm_id="typed")
        row = await x.stored(result["outcome_id"])
        assert row["farm_id"] is None and row["actual_yield_t_ha"] == 3
        assert not row["matured_within_lag"]


def test_manual_season_observation_never_creates_learning_labels(monkeypatch):
    _run(_manual, monkeypatch)


async def _manual(x):
    from fastapi import HTTPException

    r = await x.post(None, season_id=x.season, actual_yield_t_ha=3.0, predicted_yield_t_ha=3.0)
    row = await x.stored(r["outcome_id"])
    assert row["season_id"] == x.season and row["farm_id"] == x.farm
    assert (
        row["actual_yield_t_ha"] == 3
        and row["predicted_yield_t_ha"] is None
        and not row["matured_within_lag"]
    )
    x.mirror.assert_not_awaited()
    for claim in ({"season_id": "other"}, {"farm_id": "other"}):
        with pytest.raises(HTTPException) as exc:
            await x.post(None, **claim)
        assert exc.value.status_code == 422


@pytest.mark.parametrize("stale", ["unmatched", "overlap"])
def test_pending_invalid_legacy_reference_can_complete_without_training(monkeypatch, stale):
    _run(_legacy, monkeypatch, stale)


async def _legacy(x, stale):
    rid = await x.issue(provenance=False)
    if stale == "overlap":
        await x.db.execute(
            """INSERT INTO seasons(season_id,tenant_id,field_id,crops,sowing_date,status)
            VALUES($1,$2::uuid,$3,'["wheat"]',$4,'closed')""",
            uuid4().hex,
            x.tenant,
            x.field,
            x.today - timedelta(days=190),
        )
    oid = await x.existing(rid, sid=x.season if stale == "overlap" else "free text")
    res = await x.post(rid, actual_yield_t_ha=4.2)
    assert res["outcome_id"] == oid
    row = await x.stored(oid)
    assert row["season_id"] is None and row["actual_yield_t_ha"] == Decimal("4.2")
    assert row["predicted_yield_t_ha"] is None and not row["matured_within_lag"]


def test_identical_legacy_replay_is_read_only_but_ambiguous_completion_is_refused(monkeypatch):
    _run(_duplicates, monkeypatch)


async def _duplicates(x):
    from fastapi import HTTPException

    rid = await x.issue()
    first = await x.existing(rid)
    second = await x.existing(rid)
    replay = await x.post(rid, accepted=True)
    assert replay["replayed"] and replay["outcome_id"] == first
    with pytest.raises(HTTPException) as exc:
        await x.post(rid, actual_yield_t_ha=4.2)
    assert exc.value.status_code == 409
    for oid in (first, second):
        assert (await x.stored(oid))["actual_yield_t_ha"] is None
    await x.db.execute(
        "UPDATE recommendation_outcomes SET accepted=false WHERE outcome_id=$1", second
    )
    with pytest.raises(HTTPException) as exc:
        await x.post(rid, accepted=True)
    assert exc.value.status_code == 409
    x.mirror.assert_not_awaited()


def test_explicit_contradiction_or_cross_farm_history_cannot_be_repaired(monkeypatch):
    _run(_mismatch, monkeypatch)


async def _mismatch(x):
    from fastapi import HTTPException

    rid = await x.issue()
    for claim in ({"farm_id": "other"}, {"season_id": "other"}):
        with pytest.raises(HTTPException) as exc:
            await x.post(rid, **claim)
        assert exc.value.status_code == 422
    await x.existing(rid, owner="other")
    with pytest.raises(HTTPException) as exc:
        await x.post(rid, actual_yield_t_ha=3.1)
    assert exc.value.status_code == 409
    x.mirror.assert_not_awaited()


@pytest.mark.parametrize("mode", ["platform_sor", "decision_service"])
def test_blocked_advice_cannot_be_accepted_after_farm_transfer(monkeypatch, mode):
    _run(_blocked, monkeypatch, mode)


async def _blocked(x, mode):
    from api.routers import recommendations
    from fastapi import HTTPException

    x.patch.setattr(
        recommendations,
        "get_platform_decision_sor_mode",
        lambda: SimpleNamespace(strict_decision_service_required=mode == "decision_service"),
    )
    rid = await x.issue(old_farm="previous", advice={"status": "blocked"})
    with pytest.raises(HTTPException) as exc:
        await x.post(rid, accepted=True)
    assert exc.value.status_code == 422
    # Installed phones show a plain sentence and print anything else as it is.
    assert isinstance(exc.value.detail, str) and "محجوبة" in exc.value.detail
    x.mirror.assert_not_awaited()
    if mode == "platform_sor":
        # Only the advice's own status counts, as on the phone's button.
        part = await x.issue(advice={"fertilizer": {"status": "blocked"}})
        assert (await x.post(part, accepted=True))["recorded"]
        # Rejecting it first opens no way to accept it.
        refused = await x.issue(advice={"status": "blocked"})
        await x.post(refused, accepted=False)
        with pytest.raises(HTTPException) as exc:
            await x.post(refused, accepted=True)
        assert exc.value.status_code == 422
        # An acceptance stored before this rule still takes the yield reported with it.
        oid = await x.existing(rid, owner="previous")
        done = await x.post(rid, accepted=True, actual_yield_t_ha=4.2)
        assert done["outcome_id"] == oid and done["completed_pending"]


async def _sale(x):
    from api import harvest_models as harvest
    from api.routers import harvest_traceability as lots

    lot = uuid4().hex
    day = x.today - timedelta(days=2)
    await x.db.execute(
        """INSERT INTO harvest_lots(harvest_lot_id,tenant_id,field_id,season_id,crop,
        harvest_date,quantity_kg) VALUES($1,$2::uuid,$3,$4,'wheat',$5,8400)""",
        lot,
        x.tenant,
        x.field,
        x.season,
        day,
    )
    await x.db.execute(
        """INSERT INTO farm_operation_ledger(operation_id,tenant_id,season_id,farm_id,
         field_id,operation_type,operation_date,cost_amount,currency)
         VALUES($1,$2::uuid,$3,$4,$5,'harvest',$6,300,'YER')""",
        uuid4().hex,
        x.tenant,
        x.season,
        x.farm,
        x.field,
        day,
    )
    for event, quantity, hour in (("harvest", 8400, 10), ("sales", 100, 11)):
        result = await lots.add_custody_event(
            lot,
            lots.CustodyEventCreateRequest(
                event_type=event, quantity_kg=quantity, occurred_at=f"{day}T{hour}:00:00Z"
            ),
            idem=None,
            user=x.user,
        )
    req = harvest.HarvestReconciliationRequest(
        harvested_area_ha=2,
        lot_ids=[lot],
        sales=[
            dict(
                custody_event_id=result["custody_event_id"],
                receipt_line=uuid4().hex,
                unit_price=12,
                currency="YER",
            )
        ],
    )

    async def reconcile(db):
        return await harvest.reconcile_harvest(
            db, user=x.user, field_id=x.field, season_id=x.season, req=req
        )

    reconcile.receipt = req.sales[0].receipt_line
    return reconcile


@pytest.mark.parametrize(("actual", "matured"), [(4.0, True), (4.2, False)])
def test_prior_outcome_is_not_overwritten_or_allowed_to_rollback_harvest(
    monkeypatch, actual, matured
):
    _run(_conflict, monkeypatch, actual, matured)


async def _conflict(x, actual, matured):
    bad = await x.issue(key="a-" + uuid4().hex)
    oid = await x.existing(bad, actual=actual, matured=matured)
    good = await x.issue(key="b-" + uuid4().hex)
    reconcile = await _sale(x)
    for attempt in ("recorded", "replayed"):
        result = await reconcile(x.db)
        assert result["outcomes"]["conflict"] == 1 and result["outcomes"][attempt] == 1
        assert result["economics"]["gross_margin"] == 900
        assert result["actual_yield_t_ha"] == Decimal("4.2")
    prior = await x.stored(oid)
    assert float(prior["actual_yield_t_ha"]) == actual and prior["matured_within_lag"] == matured
    assert (
        await x.db.fetchval(
            "SELECT recommendation_id FROM harvest_outcome_links WHERE tenant_id=$1", x.tenant
        )
        == good
    )
    assert (
        await x.db.fetchval(
            "SELECT count(*) FROM farm_revenue_records WHERE tenant_id=$1", x.tenant
        )
        == 1
    )


def test_locks_cover_all_eligible_recommendations_before_first_outcome(monkeypatch):
    _run(_locks, monkeypatch)


async def _locks(x):
    keys = [await x.issue(key=k + "-" + uuid4().hex) for k in ("z", "a", "b")]
    reconcile = await _sale(x)
    probe = await x.driver.connect(os.environ["TEST_DATABASE_URL"])

    class CheckLocks:
        checked = False

        def __init__(self, conn):
            self.conn = conn

        def __getattr__(self, key):
            return getattr(self.conn, key)

        async def fetchrow(self, sql, *args):
            if "INSERT INTO recommendation_outcomes" in sql and not self.checked:
                self.checked = True
                async with probe.transaction():
                    for rid in keys:
                        assert not await probe.fetchval(
                            "SELECT pg_try_advisory_xact_lock(hashtext($1))",
                            f"reco-outcome:{x.tenant}:{rid}",
                        )
            return await self.conn.fetchrow(sql, *args)

    try:
        wrapper = CheckLocks(x.db)
        out = await reconcile(wrapper)
        assert wrapper.checked and out["outcomes"]["recorded"] == 3
    finally:
        await probe.close()


def test_a_harvest_waits_a_short_time_for_every_lock_behind_its_own(monkeypatch):
    _run(_short_waits, monkeypatch)


async def _short_waits(x):
    """Field, season and lots are held by then, so an endless wait stops their other users too."""
    from api.idempotency import LOCK_WAIT_S, WriteInProgress

    rid = await x.issue()
    reconcile = await _sale(x)

    async def written():
        return [
            await x.db.fetchval(f"SELECT count(*) FROM {table} WHERE tenant_id=$1", x.tenant)
            for table in ("farm_revenue_records", "harvest_outcome_links")
        ] + [await x.db.fetchval("SELECT harvest_digest FROM seasons WHERE season_id=$1", x.season)]

    other = await x.driver.connect(os.environ["TEST_DATABASE_URL"])
    try:
        for held, name in (
            ("hashtextextended($1, 322)", f"{x.tenant}:{reconcile.receipt}"),
            ("hashtext($1)", f"reco-outcome:{x.tenant}:{rid}"),
            ("hashtextextended($1, 0)", f"season-learning-pool:{x.tenant}"),
        ):
            async with other.transaction():
                await other.execute(f"SELECT pg_advisory_xact_lock({held})", name)
                with pytest.raises(WriteInProgress):
                    await asyncio.wait_for(reconcile(x.db), LOCK_WAIT_S + 5)
            assert await written() == [0, 0, None], name
    finally:
        await other.close()
    assert (await reconcile(x.db))["outcomes"]["recorded"] == 1
    assert await x.db.fetchval("SHOW lock_timeout") == "0"


@pytest.mark.parametrize("permanent", [409, 422])
def test_dispatch_counts_attempts_and_quarantines_only_definitive_refusals(monkeypatch, permanent):
    _run(_dispatch, monkeypatch, permanent)


async def _dispatch(x, permanent):
    from api import harvest_models as h
    from fastapi import HTTPException

    x.patch.setattr(
        h,
        "get_platform_decision_sor_mode",
        lambda: SimpleNamespace(strict_decision_service_required=True),
    )
    for _ in range(2):
        await x.issue()
    reconcile = await _sale(x)
    assert (await reconcile(x.db))["outcomes"]["pending"] == 2

    pool = LiveConnection(x.db)
    send = AsyncMock(
        side_effect=[
            HTTPException(permanent, "refused"),
            HTTPException(503, "try again"),
        ]
    )
    assert await h.dispatch_harvest(pool, send) == 0
    assert send.await_count == 2
    links = await x.db.fetch(
        "SELECT attempts,refused_status,next_attempt_at>now() AS deferred FROM harvest_outcome_links WHERE tenant_id=$1 ORDER BY refused_status",
        x.tenant,
    )
    assert [(r["attempts"], r["refused_status"], r["deferred"]) for r in links] == [
        (1, permanent, True),
        (1, None, True),
    ]
    await x.db.execute(
        "UPDATE harvest_outcome_links SET next_attempt_at=now() WHERE tenant_id=$1", x.tenant
    )
    await h.dispatch_harvest(pool, AsyncMock(return_value={}))
    attempts = await x.db.fetch(
        "SELECT attempts,refused_status FROM harvest_outcome_links WHERE tenant_id=$1 ORDER BY refused_status",
        x.tenant,
    )
    assert [(r["attempts"], r["refused_status"]) for r in attempts] == [(1, permanent), (2, None)]
    counts = (await reconcile(x.db))["outcomes"]
    assert counts["conflict"] == counts["pending"] == 1


def test_unexpected_recording_failure_keeps_the_reconciliation_atomic(monkeypatch):
    _run(_failure, monkeypatch)


async def _failure(x):
    from api.routers import recommendations
    from fastapi import HTTPException

    await x.issue()
    reconcile = await _sale(x)
    x.patch.setattr(
        recommendations,
        "_record_platform_outcome",
        AsyncMock(side_effect=HTTPException(409, "unexpected")),
    )
    with pytest.raises(HTTPException) as exc:
        await reconcile(x.db)
    assert exc.value.detail == "unexpected"
    assert not await x.db.fetchval(
        "SELECT harvest_digest FROM seasons WHERE season_id=$1", x.season
    )
    assert not await x.db.fetchval(
        "SELECT count(*) FROM harvest_outcome_links WHERE tenant_id=$1", x.tenant
    )
    assert not await x.db.fetchval(
        "SELECT count(*) FROM farm_revenue_records WHERE tenant_id=$1", x.tenant
    )


def test_unlinked_cutover_reports_use_real_writer_and_idempotency_not_an_invented_id(monkeypatch):
    _run(_cutover, monkeypatch)


async def _cutover(x):
    import importlib.util

    from api.routers import recommendations
    from fastapi import HTTPException
    from pydantic import ValidationError

    service = Path(__file__).resolve().parents[1] / "services/decision-service"
    x.patch.syspath_prepend(str(service))
    spec = importlib.util.spec_from_file_location("decision_cutover_endpoint", service / "main.py")
    endpoint = importlib.util.module_from_spec(spec)
    x.patch.setitem(sys.modules, spec.name, endpoint)
    spec.loader.exec_module(endpoint)

    # A fresh service-only shape is different from the platform schema. Use
    # temporary tables so no migration DDL can touch a shared platform table.
    def migration(n):
        return next((service / "migrations").glob(f"{n}_*.sql")).read_text(encoding="utf-8")

    await x.db.execute("SET LOCAL search_path TO pg_temp")
    initial = migration("001").split("CREATE EXTENSION IF NOT EXISTS pgcrypto;")[1]
    await x.db.execute(initial.replace("CREATE TABLE IF NOT EXISTS", "CREATE TEMP TABLE"))
    for number in ("026", "032", "040", "040"):
        await x.db.execute(migration(number))
    await x.db.execute("SET LOCAL search_path TO pg_temp,public")

    x.patch.setattr(
        sys.modules[endpoint.persist_recommendation_outcome.__module__],
        "acquire_connection",
        AsyncMock(return_value=LiveConnection(x.db)),
    )
    x.patch.setattr(endpoint, "sor_enabled", lambda: True)
    x.patch.setattr(
        recommendations,
        "get_platform_decision_sor_mode",
        lambda: SimpleNamespace(strict_decision_service_required=True),
    )
    forwarded = []

    async def send(payload, *, tenant_id):
        forwarded.append(payload)
        return await endpoint.record_recommendation_outcome(
            endpoint.RecommendationOutcomeIn.model_validate(payload), tenant_id
        )

    x.patch.setattr(recommendations, "_mirror_recommendation_outcome_to_service", send)

    async def write(amount):
        req = recommendations.OutcomeRecordRequest(
            field_id=x.field,
            crop="wheat",
            season_id=x.season,
            predicted_yield_t_ha=3.0,
            actual_yield_t_ha=amount,
        )
        return await recommendations.record_recommendation_outcome(
            req, idem="report-1", user=x.user
        )

    initial = await write(4.2)
    replay = await write(4.2)
    assert replay["replayed"] and initial["outcome_id"] == replay["outcome_id"]
    with pytest.raises(HTTPException) as exc:
        await write(4.3)
    assert exc.value.status_code == 409
    rows = await x.db.fetch("SELECT * FROM recommendation_outcomes")
    assert len(rows) == await x.db.fetchval("SELECT count(*) FROM decision_outbox_events") == 1
    row = rows[0]
    assert row["recommendation_id"] is None and row["season_id"] == x.season
    assert row["actual_yield_t_ha"] == Decimal("4.2")
    assert row["predicted_yield_t_ha"] is None and not row["matured_within_lag"]
    payload = forwarded[0]
    for claim in (
        {"source": "verified_harvest"},
        {"matured_within_lag": True},
        {"predicted_yield_t_ha": 4},
        {"farm_id": " "},
        {"season_binding_source": "verified_season"},
    ):
        with pytest.raises(ValidationError, match="invalid_unlinked_observation"):
            endpoint.RecommendationOutcomeIn.model_validate(
                {**payload, "metadata": {**payload["metadata"], **claim}}
            )
    # A field with no farm still reports its yield; leaving the farm out is a caller's mistake.
    meta = {**payload["metadata"], "farm_id": None}
    endpoint.RecommendationOutcomeIn.model_validate({**payload, "metadata": meta})
    del meta["farm_id"]
    with pytest.raises(ValidationError, match="invalid_unlinked_observation"):
        endpoint.RecommendationOutcomeIn.model_validate({**payload, "metadata": meta})
    await x.db.execute("UPDATE fields SET farm_id=NULL WHERE field_id=$1", x.field)
    farmless = await recommendations.record_recommendation_outcome(
        recommendations.OutcomeRecordRequest(field_id=x.field, crop="wheat", actual_yield_t_ha=3.1),
        idem="report-2",
        user=x.user,
    )
    row = await x.stored(farmless["outcome_id"])
    assert row["farm_id"] is None and row["actual_yield_t_ha"] == Decimal("3.1")


@pytest.mark.parametrize("cutover", [True, False], ids=["decision_service", "platform_sor"])
def test_season_comes_from_the_record_and_another_farm_is_refused_first(monkeypatch, cutover):
    _run(_scope, monkeypatch, cutover)


async def _scope(x, cutover):
    from api.routers import recommendations
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import HTTPException

    x.patch.setattr(
        recommendations,
        "get_platform_decision_sor_mode",
        lambda: SimpleNamespace(strict_decision_service_required=cutover),
    )
    x.mirror.return_value = {"persisted": True, "authoritative": True, "outcome_id": 88}
    rid = await x.issue()
    outsider = UserSchema(str(uuid4()), x.tenant, UserRole.MANAGER, "manager")
    outsider.farm_scope_loaded, outsider.farm_ids_access = True, ["other"]
    req = recommendations.OutcomeRecordRequest(
        field_id=x.field, crop="wheat", recommendation_id=rid
    )
    for call in (
        recommendations.record_recommendation_outcome(req, idem="key", user=outsider),
        recommendations.get_recommendation(rid, user=outsider),
    ):
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code in {403, 404}
    x.mirror.assert_not_awaited()
    count = "SELECT count(*) FROM recommendation_outcomes WHERE tenant_id=$1::uuid"
    assert await x.db.fetchval(count, x.tenant) == 0

    result = await x.post(rid)
    if cutover:
        assert result["outcome_id"] == 88
        payload = x.mirror.await_args.args[0]
        assert payload["season_id"] == x.season and payload["metadata"]["farm_id"] == x.farm
    else:
        row = await x.stored(result["outcome_id"])
        assert (row["season_id"], row["farm_id"]) == (x.season, x.farm)
    sent = x.mirror.await_count
    with pytest.raises(HTTPException) as exc:
        await x.post(rid, season_id="wrong")
    assert exc.value.status_code == 422 and x.mirror.await_count == sent
