"""Routes, tables and events in the capability mapping come from code, never from documents.

`capability_mapping_engine` reads route, table and event strings from every file it maps
to a capability. Before this test it did so for plans, docs, certification evidence and CI
gates too, so a plan that named a schema id next to a capability id was counted as that
capability's event evidence (found by Devin on #1602). Runtime code outside services/
(agents/, shared/, sentinel_hub/, top-level contracts) keeps its evidence.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_ENGINE = _ROOT / "scripts" / "ci" / "capability_mapping_engine.py"
_MAPPING = (
    _ROOT / "docs" / "capability-registry" / "generated" / "mapping" / "capability_mapping.json"
)

_DOCUMENTS = (
    "docs/plans/SAHOOL_UNIFIED_EXECUTION_PLAN_AR.md",
    "docs/architecture/helm_compose_workload_ledger.json",
    "certification/evidence/soil_ingest_native_postgres_20261003.json",
    "runtime-verification/functional_probes/sahool-platform.json",
    "scripts/ci/weather_service_real_contract_gate.py",
    "scripts/diagnostics/titiler_parity.py",
    # A plan inside a service tree is still a document (reported on #1603).
    "services/sahool-platform/docs/POSTGRESQL_MIGRATION_PLAN.md",
    "skills/sahool-gis/NDVI_TIMELINE.md",
    "sahool-brain/log.md",
    "README.md",
    ".github/workflows/ci.yml",
)
_CODE = (
    "services/field-management-service/main.py",
    "frontend/src/pages/LoginPage.tsx",
    "mobile/lib/main.dart",
    "migrations/v289_scouting_verification_bridge.sql",
    "tests_v9/test_x.py",
    "agents/notification/agent.py",
    "shared/nats_stream_contract.py",
    "sentinel_hub/vegetation_real.py",
    "event_publish_contracts.yaml",
    # Operational tools outside the CI gates keep their links (impact derivation).
    "scripts/migrations/report_not_valid_constraint_violations.py",
    "scripts/e2e/canonical_projection_jetstream_roundtrip.py",
)


def _engine():
    spec = importlib.util.spec_from_file_location("capability_mapping_engine", _ENGINE)
    assert spec is not None and spec.loader is not None, f"cannot load {_ENGINE}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_documents_supply_no_implementation_evidence_and_code_does():
    engine = _engine()
    for path in _DOCUMENTS:
        assert not engine.supplies_implementation_evidence(path), path
    for path in _CODE:
        assert engine.supplies_implementation_evidence(path), path


def _source(value: str) -> str:
    return value.rsplit(" @ ", 1)[1].rsplit(":", 1)[0]


def test_the_generated_mapping_has_no_route_table_or_event_from_a_document():
    data = json.loads(_MAPPING.read_text(encoding="utf-8"))
    sources = set()
    for cap in data["capabilities"]:
        for dim in ("routes", "database", "events"):
            for item in cap.get(dim, []):
                value = item.get("value") if isinstance(item, dict) else None
                if value and " @ " in value:
                    sources.add(_source(value))
    leaked = sorted(
        s
        for s in sources
        if s.lower().startswith(
            (
                "docs/",
                "certification/",
                "sahool-brain/",
                "scripts/ci/",
                "scripts/diagnostics/",
                "skills/",
            )
        )
        or s.lower().endswith(".md")
    )
    assert leaked == [], leaked[:10]
    # Runtime code outside services/ is still read.
    assert "agents/notification/agent.py" in sources
    assert "event_publish_contracts.yaml" in sources


@pytest.mark.parametrize(
    ("cid", "source", "unrelated"),
    [
        (
            "IRR-008",
            "sahool-platform/api/canonical_as_applied_irrigation.py",
            "execution_receipt = read_execution_receipt()\n",
        ),
        (
            "IRR-010",
            "sahool-platform/api/canonical_salinity_state.py",
            "leaching_fraction = model.leaching_fraction\nleaching_feasible = True\n",
        ),
        (
            "OPS-008",
            "field-management-service/fm_task_inspection.py",
            "worker_identity = verify_worker_identity()\ninspector_roles = []\n",
        ),
    ],
)
def test_domain_terms_require_corresponding_evidence(cid, source, unrelated):
    engine = _engine()

    def score(path, code):
        reading = engine.scoring_text(path, code, "backend")
        return engine.score_blob(cid, {}, path, reading.hay_path, reading.hay, reading.id_text)[0]

    path = "services/" + source
    assert score(path, (_ROOT / path).read_text(encoding="utf-8")) >= 8
    assert score(path, unrelated * 8) < 8
    assert score("services/example/main.py", unrelated * 8) < 8


def test_domain_terms_preserve_distinct_receipt_and_application_evidence():
    engine = _engine()
    needed = [
        ("PA-004", "migrations/v178_canonical_as_applied_irrigation_truth.sql"),
        ("IRR-008", "tests_v9/test_canonical_as_applied_irrigation.py"),
        ("DEC-006", "services/decision-service/tests/test_wx10_11b_execution_delivery_receipt.py"),
        ("PA-004", "services/sahool-platform/api/canonical_as_applied_irrigation.py"),
        ("IRR-008", "services/sahool-platform/api/canonical_as_applied_irrigation.py"),
        ("IRR-010", "services/sahool-platform/api/canonical_salinity_state.py"),
        ("OPS-008", "services/field-management-service/fm_task_inspection.py"),
    ]
    caps = engine.load_registry()
    for expected, path in needed:
        kind = "tests" if "/tests/" in path or path.startswith("tests_v9/") else "backend"
        r = engine.scoring_text(path, (_ROOT / path).read_text(encoding="utf-8"), kind)
        scores = {
            c["id"]: engine.score_blob(c["id"], c, path, r.hay_path, r.hay, r.id_text)[0]
            for c in caps
        }
        assert scores[expected] >= max(8, max(scores.values()) - 3), (expected, path, scores)


def test_event_extraction_distinguishes_schema_and_labels_from_emissions():
    engine = _engine()
    source = (
        'SCHEMA_VERSION: str = "irrigation.result.v1"\n'
        'path = "v178_irrigation_truth.sql"\n'
        'label = "تربة"; _finite_nonnegative(soil.depth_cm, "soil.depth_cm")\n'
        '_digest(soil.evidence_digest, "soil.evidence_digest")\n'
        '_aware(soil.sampled_at, "soil.sampled_at")\n'
        'publish("irrigation.result.v1")\n'
        'publish("soil.depth_cm")\n'
    )
    assert engine.event_items("service.py", source) == [
        "irrigation.result.v1 @ service.py:6",
        "soil.depth_cm @ service.py:7",
    ]


def test_permissions_failure_codes_and_fixture_types_are_not_publications():
    engine = _engine()
    source = (
        'tool(required_capabilities=["weather.read"])\n'
        'if failure.code == "weather.stale": pass\n'
        'row = {"event_type": "weather.rain"}\n'
        'publish("weather.read")\n'
    )
    assert engine.event_items("tests_v9/test_events.py", source) == [
        "weather.read @ tests_v9/test_events.py:4"
    ]
    assert "weather.rain @ service.py:3" in engine.event_items("service.py", source)
