from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_compat_migration_converges_identity_without_collapsing_recommendation_history():
    sql = (
        ROOT / "services/decision-service/migrations/032_recommendation_outcomes_cutover_compat.sql"
    ).read_text()
    for column in (
        "outcome_id",
        "idempotency_key",
        "request_hash",
        "decision_id",
        "outcome",
        "confidence",
        "metadata",
        "updated_at",
        "farm_id",
        "crop",
        "predicted_yield_t_ha",
        "actual_yield_t_ha",
        "accepted",
        "matured_within_lag",
        "issued_at",
        "outcome_recorded_at",
    ):
        assert f"ADD COLUMN IF NOT EXISTS {column}" in sql
    assert "pk_cols = ARRAY['tenant_id','recommendation_id']" in sql
    assert "PRIMARY KEY (outcome_id)" in sql
    assert "ux_recommendation_outcomes_tenant_idempotency" in sql
    assert "UNIQUE INDEX" in sql
    assert (
        "tenant_recommendation" in sql
        and "UNIQUE INDEX IF NOT EXISTS ux_recommendation_outcomes_tenant_recommendation" not in sql
    )


def test_authoritative_persistence_uses_idempotency_not_recommendation_id_as_uniqueness():
    src = (ROOT / "services/decision-service/persistence.py").read_text()
    start = src.index("def _recommendation_outcome_request_hash")
    end = src.index("async def read_outcomes_for_reconcile", start)
    body = src[start:end]
    assert "ON CONFLICT (tenant_id, idempotency_key)" in body
    assert "ON CONFLICT (tenant_id, recommendation_id)" not in body
    assert "idempotency_key reused with different" in body
    assert "RETURNING outcome_id, request_hash" in body
    assert 'metadata.get("predicted_yield_t_ha")' in body
    assert 'metadata.get("actual_yield_t_ha")' in body
    assert "if not replayed:" in body  # no duplicate outbox event on replay


def test_service_contract_accepts_idempotency_and_exposes_compatibility_identity():
    src = (ROOT / "services/decision-service/main.py").read_text()
    model = src[src.index("class RecommendationOutcomeIn") : src.index("class LearningUpdateIn")]
    assert "idempotency_key: str | None = None" in model
    start = src.index('@app.post("/v1/recommendation-outcomes")')
    end = src.index('@app.post("/v1/learning/updates")', start)
    body = src[start:end]
    assert '"outcome_id": persisted.get("outcome_id")' in body
    assert '"replayed": bool(persisted.get("replayed", False))' in body
    assert '"authoritative": True' in body


def _receipt(*, verified=True):
    from types import SimpleNamespace

    return SimpleNamespace(
        recommendation_id="r1",
        decision_id=None,
        field_id="f1",
        season_id="s1",
        outcome="actual_recorded",
        confidence=None,
        idempotency_key="harvest:" + "a" * 64 if verified else "manual:key",
        metadata={
            "source": "verified_harvest" if verified else "manual",
            "harvest_digest": "b" * 64,
            "actual_yield_t_ha": 3.2,
            "predicted_yield_t_ha": 3.0,
            "matured_within_lag": True,
            "crop": "wheat",
            "farm_id": "farm-1",
        },
    )


def _decision_writer(monkeypatch, *, history=(), prior=None):
    import importlib.util
    from unittest.mock import AsyncMock, MagicMock

    spec = importlib.util.spec_from_file_location(
        "decision_outcome_adapter", ROOT / "services/decision-service/persistence.py"
    )
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    conn = AsyncMock()
    conn.transaction = MagicMock(return_value=AsyncMock())
    conn.fetch.return_value = history

    async def fetchrow(sql, *args):
        if "INSERT INTO recommendation_outcomes" in sql:
            return {"outcome_id": 88, "request_hash": args[10]}
        return prior

    conn.fetchrow.side_effect = fetchrow
    monkeypatch.setattr(adapter, "_connect", AsyncMock(return_value=conn))
    monkeypatch.setattr(adapter, "_lookup_content_digest", AsyncMock(return_value=None))
    monkeypatch.setattr(adapter, "emit_outbox_event", AsyncMock())
    return adapter, conn


def _observation(**change):
    return {
        "field_id": "f1",
        "farm_id": "farm-1",
        "season_id": "s1",
        "crop": "wheat",
        "outcome_id": 12,
        "accepted": True,
        "actual_yield_t_ha": None,
        "predicted_yield_t_ha": 3.0,
        "matured_within_lag": True,
        **change,
    }


def test_harvest_delivery_reuses_same_actual_and_refuses_conflicting_actual(monkeypatch):
    import asyncio

    import pytest

    for prior in (3.2, 4.5):
        history = [_observation(actual_yield_t_ha=prior)]
        writer, conn = _decision_writer(monkeypatch, history=history)
        write = writer.persist_recommendation_outcome(tenant_id="t", payload=_receipt())
        if prior == 3.2:
            result = asyncio.run(write)
            assert result["outcome_id"] == 12 and result["replayed"]
        else:
            with pytest.raises(ValueError, match="outcome_already_recorded"):
                asyncio.run(write)
        assert not any("INSERT INTO" in call.args[0] for call in conn.fetchrow.await_args_list)
        writer.emit_outbox_event.assert_not_awaited()


def test_harvest_delivery_preserves_last_pending_acceptance_and_serializes(monkeypatch):
    import asyncio
    import json

    history = [_observation(), _observation(outcome_id=11, accepted=False)]
    writer, conn = _decision_writer(monkeypatch, history=history)
    receipt = _receipt()
    expected_hash = writer._recommendation_outcome_request_hash(receipt)
    result = asyncio.run(writer.persist_recommendation_outcome(tenant_id="t", payload=receipt))
    assert result["outcome_id"] == 88 and not result["replayed"]
    assert any("pg_advisory_xact_lock" in call.args[0] for call in conn.execute.await_args_list)
    assert "ORDER BY issued_at DESC, outcome_id DESC" in conn.fetch.await_args.args[0]
    args = conn.fetchrow.await_args.args[1:]
    assert args[15] is True and json.loads(args[7])["accepted"] is True
    assert args[10] == expected_hash
    writer.emit_outbox_event.assert_awaited_once()


def test_manual_observations_keep_independent_replay_identity(monkeypatch):
    import asyncio

    writer, conn = _decision_writer(monkeypatch, history=[_observation(actual_yield_t_ha=3.2)])
    result = asyncio.run(
        writer.persist_recommendation_outcome(tenant_id="t", payload=_receipt(verified=False))
    )
    assert result["outcome_id"] == 88 and not result["replayed"]
    conn.fetch.assert_not_awaited()
    writer.emit_outbox_event.assert_awaited_once()


def test_harvest_never_relabels_earlier_scope_or_unverified_labels(monkeypatch):
    import asyncio

    import pytest

    for changes in (
        {"season_id": "s2"},
        {"farm_id": "f2"},
        {"matured_within_lag": False},
        {"predicted_yield_t_ha": 2.0},
    ):
        writer, conn = _decision_writer(
            monkeypatch, history=[_observation(actual_yield_t_ha=3.2, **changes)]
        )
        with pytest.raises(ValueError, match="existing_outcome"):
            asyncio.run(writer.persist_recommendation_outcome(tenant_id="t", payload=_receipt()))
        assert not any(
            "UPDATE recommendation" in call.args[0] for call in conn.execute.await_args_list
        )
        writer.emit_outbox_event.assert_not_awaited()


def test_harvest_duplicate_key_requires_the_same_hash(monkeypatch):
    import asyncio

    import pytest

    prior = {"outcome_id": 121, "request_hash": "different"}
    writer, conn = _decision_writer(monkeypatch, prior=prior)
    receipt = _receipt()
    with pytest.raises(ValueError, match="idempotency_key reused"):
        asyncio.run(writer.persist_recommendation_outcome(tenant_id="t", payload=receipt))
    prior["request_hash"] = writer._recommendation_outcome_request_hash(receipt)
    result = asyncio.run(writer.persist_recommendation_outcome(tenant_id="t", payload=receipt))
    assert result["outcome_id"] == 121 and result["replayed"]
    conn.fetch.assert_not_awaited()
    writer.emit_outbox_event.assert_not_awaited()


def test_permanent_harvest_refusals_do_not_look_like_outages(monkeypatch):
    import asyncio
    import importlib.util
    from unittest.mock import AsyncMock

    import pytest
    from fastapi import HTTPException

    folder = ROOT / "services/decision-service"
    monkeypatch.syspath_prepend(str(folder))
    spec = importlib.util.spec_from_file_location("decision_receipt_endpoint", folder / "main.py")
    endpoint = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(endpoint)
    monkeypatch.setattr(endpoint, "sor_enabled", lambda: True)
    for reason, status in (
        ("existing_outcome_labels_unverified", 409),
        ("existing_outcome_scope_mismatch", 409),
        ("outcome_already_recorded", 409),
        ("ambiguous_outcome", 409),
        ("invalid_verified_harvest_receipt", 422),
    ):
        monkeypatch.setattr(
            endpoint, "persist_recommendation_outcome", AsyncMock(side_effect=ValueError(reason))
        )
        with pytest.raises(HTTPException) as exc:
            asyncio.run(endpoint.record_recommendation_outcome(_receipt(), "t"))
        assert exc.value.status_code == status and exc.value.detail == reason
    monkeypatch.setattr(
        endpoint, "persist_recommendation_outcome", AsyncMock(side_effect=ValueError("unexpected"))
    )
    with pytest.raises(ValueError, match="unexpected"):
        asyncio.run(endpoint.record_recommendation_outcome(_receipt(), "t"))


def test_harvest_never_selects_one_of_two_completed_observations(monkeypatch):
    import asyncio

    import pytest

    history = [
        _observation(outcome_id=oid, actual_yield_t_ha=3.2, season_id=None) for oid in (11, 12)
    ]
    writer, conn = _decision_writer(monkeypatch, history=history)
    with pytest.raises(ValueError, match="ambiguous_outcome"):
        asyncio.run(writer.persist_recommendation_outcome(tenant_id="t", payload=_receipt()))
    assert not any("UPDATE recommendation" in call.args[0] for call in conn.execute.await_args_list)
    writer.emit_outbox_event.assert_not_awaited()
