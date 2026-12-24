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
