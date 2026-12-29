from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/architecture/s5_exec_01_edge_freeze.py"
SPEC = importlib.util.spec_from_file_location("s5_edge_freeze", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mod)


def test_frozen_runtime_surface_and_legacy_receipt_are_stable():
    data = mod.build()
    # The authority-bearing migration surface is unchanged even though end-state tests and
    # destination-service witnesses have legitimately grown since the original freeze.
    assert data["runtime_migration_surface_counts"] == {"total": 28, "reads": 23, "writes": 5}
    assert data["frozen_runtime_migration_surface_counts"] == {
        "total": 28,
        "reads": 23,
        "writes": 5,
    }
    assert data["runtime_migration_surface_fingerprint_sha256"] == (
        "3c9d3d18b108f2a68d5eb6e0232ed59964d178052147acaf74162a7df3c75a03"
    )
    assert (
        data["runtime_migration_surface_fingerprint_sha256"]
        == data["runtime_migration_surface_frozen_sha256"]
    )
    assert data["runtime_writer_surface_fingerprint_sha256"] == (
        "df377b77f7a854d48fc984d4bf4699bc3cb287df3a6b0ea22885a487163151a5"
    )
    assert (
        data["runtime_writer_surface_fingerprint_sha256"]
        == data["runtime_writer_surface_frozen_sha256"]
    )
    # Compatibility receipt remains the original full-graph freeze value. The observed full
    # graph may equal it (as on this main-based forward-port) or may grow via non-authority
    # witnesses; authority is frozen by the runtime migration fingerprint above.
    assert data["edge_fingerprint_sha256"] == (
        "34f240e7e3ca33dcdcc3b54dd88e3ce6c9052b4bb540ee3901ad2f3801088c1a"
    )
    assert isinstance(data["observed_edge_fingerprint_sha256"], str)
    assert len(data["observed_edge_fingerprint_sha256"]) == 64
    assert mod.invariant_findings(data) == []


def test_runtime_writer_cutover_set_is_exact():
    data = mod.build()
    actual = {row["table"]: row["writers"] for row in data["writer_cutover_set_runtime_only"]}
    assert actual == {
        "recommendation_outcomes": ["services/sahool-platform/api/routers/recommendations.py"],
        "outcome_record": ["services/sahool-platform/api/routers/decision_record.py"],
        "decision_record": [
            "services/sahool-platform/api/routers/decision_record.py",
            "services/sahool-platform/api/routers/weather.py",
        ],
        "dispatch_decisions": [],
        "online_learning_updates": ["services/sahool-platform/api/phase_runtime_store.py"],
    }


def test_generator_owns_edge_class_and_artifact_is_exact():
    generated = mod.build()
    stored = json.loads(
        (ROOT / "docs/architecture/s5_exec_01_edge_freeze.json").read_text(encoding="utf-8")
    )
    assert stored == generated
    assert all(
        edge["edge_class"] in {"runtime", "test_witness"}
        for batch in generated["migration_batches"].values()
        for cls in ("runtime", "test_witness")
        for direction in ("reads", "writes")
        for edge in batch[cls][direction]
    )


def test_test_witnesses_are_not_migration_surface_and_cannot_fall_below_freeze_floor():
    data = mod.build()
    assert (
        data["counts"]["test_witness_total"]
        >= data["non_migration_witness_floor"]["test_witness_total"]
    )
    assert (
        data["counts"]["decision_service_total"]
        >= data["non_migration_witness_floor"]["decision_service_total"]
    )
    assert "NOT migration surface" in data["test_witness_policy"]

    # Growth is allowed; a loss below the original witness receipt is fail-closed.
    mutated = dict(data)
    mutated["counts"] = dict(data["counts"], test_witness_total=18)
    assert any("NON_MIGRATION_WITNESS_FLOOR_BREACH" in x for x in mod.invariant_findings(mutated))


def test_runtime_surface_growth_is_fail_closed_even_if_observed_graph_is_regenerated():
    data = mod.build()
    mutated = dict(data)
    mutated["runtime_migration_surface_fingerprint_sha256"] = "0" * 64
    assert "RUNTIME_MIGRATION_SURFACE_FINGERPRINT_DRIFT" in mod.invariant_findings(mutated)


def test_dispatch_writer_cannot_return_to_the_runtime_surface():
    data = mod.build()
    data["runtime_migration_surface_counts"] = {"total": 29, "reads": 23, "writes": 6}
    data["runtime_writer_surface_fingerprint_sha256"] = (
        "c6820171e88b4f785d49f88023828bc59fd32a5b260a42d52a1f0d952376786a"
    )
    assert set(mod.invariant_findings(data)) == {
        "RUNTIME_MIGRATION_SURFACE_COUNT_DRIFT",
        "RUNTIME_WRITER_SURFACE_FINGERPRINT_DRIFT",
    }


def test_platform_sources_hold_exactly_the_frozen_edges_whatever_the_stored_graph_says():
    """The freeze is checked against ``dependency_graph.generated.json``, which a branch may leave
    old: new readers of the decision tables then stay unseen until the next regeneration (#2042).
    Here the platform's own sources are read, with the graph's rule for a read and a write."""
    frozen = json.loads(
        (ROOT / "docs/architecture/s5_exec_01_edge_freeze.json").read_text(encoding="utf-8")
    )
    verbs = {"reads": "FROM|JOIN", "writes": r"INSERT\s+INTO|UPDATE|DELETE\s+FROM"}
    sources = {
        path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
        for path in (ROOT / "services/sahool-platform").rglob("*.py")
        if "tests" not in path.parts and not path.name.startswith("test_")
    }
    for table in mod.IDENTITIES:
        for relation, verb in verbs.items():
            asked = re.compile(rf'\b(?:{verb})\s+(?:(?:public|core)\.)?"?{table}"?', re.I)
            stored = frozen["migration_batches"][table]["runtime"][relation]
            assert sorted(rel for rel, text in sources.items() if asked.search(text)) == [
                edge["evidence"] for edge in stored
            ], (table, relation)
