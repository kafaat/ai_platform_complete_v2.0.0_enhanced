from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_phase6_migration_registered_and_rls_protected():
    manifest = (ROOT / "migrations" / "MANIFEST.txt").read_text(encoding="utf-8")
    assert "v108_phase10_feature_store_model_registry_runtime.sql" in manifest
    sql = (ROOT / "migrations" / "v108_phase10_feature_store_model_registry_runtime.sql").read_text(
        encoding="utf-8"
    )
    for table in [
        "feature_definitions_runtime",
        "feature_set_versions_runtime",
        "offline_dataset_versions_runtime",
        "model_versions_runtime",
        "model_serving_aliases_runtime",
        "model_promotion_history_runtime",
        "model_rollback_history_runtime",
    ]:
        assert f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY" in sql
        assert f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY" in sql


def test_phase10_api_exposes_feature_store_and_model_registry_runtime_endpoints():
    api = (
        ROOT / "services" / "sahool-platform" / "api" / "phase10_continuous_learning.py"
    ).read_text(encoding="utf-8")
    for route in [
        "/feature-store/register",
        "/feature-store/offline-dataset",
        "/feature-store/online-materialization",
        "/feature-store/point-in-time",
        "/models/register",
        "/models/serving/promote",
        "/models/serving/rollback",
    ]:
        assert route in api


def test_phase10_persistence_adapter_knows_production_runtime_tables():
    adapter = (ROOT / "services" / "sahool-platform" / "api" / "phase_runtime_store.py").read_text(
        encoding="utf-8"
    )
    # Verify both the call path from Phase 10 and each owner's concrete command.
    for table in ("feature_definitions_runtime", "offline_dataset_versions_runtime"):
        assert table in adapter
    assert "await evidence_commands.capture_features(" in adapter
    raster = (ROOT / "services/raster-service/evidence_commands.py").read_text(encoding="utf-8")
    assert "INSERT INTO point_in_time_snapshots_runtime" in raster
    assert 'await record_learning(conn, tenant, "model", model)' in adapter
    learning = (ROOT / "migrations/v342_ml_owner_commands.sql").read_text(encoding="utf-8")
    assert "INSERT INTO public.model_versions_runtime" in learning
    models = (ROOT / "services/agriai-engine/model_commands.py").read_text(encoding="utf-8")
    assert "await model_commands.request_promotion(" in adapter
    assert "await model_commands.plan_rollback(" in adapter
    for table in [
        "model_serving_aliases_runtime",
        "model_promotion_history_runtime",
        "model_rollback_history_runtime",
    ]:
        assert "INSERT INTO " + table in models
