"""Evidence extraction, weighting and proven dependencies in the capability map (R1/R2/R3).

The test-impact recall review (2026-11-09, anchor e374faf90) traced seven historical miss
events to the map, not to the escalation policy:

* R1 — one word scored twice: title "GDD" + alias "gdd" both normalize to ``gdd``.
* R2 — non-functional text counted: a fixture row ``"capability_id": "SOIL-001"`` gave a
  diagnostics test SOIL-001; comments about an MFA incident gave the shared loader SEC-004;
  a *software* inventory was read as farm inventory (FM-007).
* R3 — lexical similarity standing in for dependency: the token-guard test reads
  ``services/guardrails-engine/main.py`` by AST, the weather test imports ``open_meteo``,
  yet neither link existed.

Each class has a positive and a negative control here, and the seven events keep the
category they must have against the shipped map: SELECTED by a proven dependency, or
ESCALATED/FLOOR for a stated reason — never a domain link invented to look SELECTED.
SELECTED is a plan category, not an execution receipt.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses in the gate resolve through sys.modules
    spec.loader.exec_module(module)
    return module


ENGINE = _load("_r123_capability_mapping_engine", "scripts/ci/capability_mapping_engine.py")
SELECTOR = _load("_r123_test_impact", "scripts/ci/test_impact.py")
GATE = SELECTOR._engine()


def _cap(title: str) -> dict:
    return {"title": {"en": title}}


def _score(cid: str, title: str, rel: str, text: str, kind: str = "tests"):
    reading = ENGINE.scoring_text(rel, text, kind)
    return ENGINE.score_blob(cid, _cap(title), rel, reading.hay_path, reading.hay, reading.id_text)


# ── R1: normalize, then de-duplicate ────────────────────────────────────────────────


def test_equivalent_spellings_are_one_scoring_term():
    terms = ENGINE._scoring_terms("WX-006", "GDD")
    assert terms == (("gdd", ("GDD", "gdd")), ("growing degree", ("growing degree",)))


def test_gdd_and_gdd_do_not_double_count():
    score, hits = _score("WX-006", "GDD", "pkg/module.py", "x = accumulate_gdd(gdd, gdd)\n")
    # three occurrences of ONE term: 2 + 3 = 5, below the 8-point threshold. Before R1
    # the same text scored 10 (content:GDD + content:gdd) and bound the file.
    assert score == 5
    assert "content:GDD" in hits and "content:gdd" not in hits
    assert "dedup:GDD=gdd" in hits


def test_a_single_term_vocabulary_binds_only_by_repetition():
    two = _score("SAT-004", "NDMI", "pkg/indices.py", "ndmi = ndmi_band\n")[0]
    six = _score("SAT-004", "NDMI", "pkg/indices.py", "ndmi = " + " + ".join(["ndmi"] * 5) + "\n")
    assert two < 8, "two mentions bound NDMI only through the old double count"
    assert six[0] >= 8, six


# ── R2: comments, docstrings and fixture data are not functional evidence ───────────

_FIXTURE_TEST = '''"""A generic builder test."""
import json

def test_builder(tmp_path):
    # SOIL-001 in a comment
    row = {"capability_id": "SOIL-001", "entrypoints": ["POST /api/v1/soil"]}
    (tmp_path / "x.json").write_text(json.dumps({"capabilities": [row]}))
'''


def test_a_capability_id_in_a_fixture_row_is_not_explicit_evidence():
    score, hits = _score("SOIL-001", "Soil profile", "tests_v9/test_builder.py", _FIXTURE_TEST)
    assert "explicit_id" not in hits
    assert score < 8


def test_a_capability_id_in_functional_code_still_counts():
    text = 'def test_x(result):\n    assert result.capability == "SOIL-001"\n'
    _, hits = _score("SOIL-001", "Soil profile", "tests_v9/test_x.py", text)
    assert "explicit_id" in hits


def test_fixture_stripping_is_limited_to_test_files():
    text = 'EXAMPLE = {"capability_id": "SOIL-001"}\n'
    _, hits = _score("SOIL-001", "Soil profile", "services/soil/models.py", text, "backend")
    assert "explicit_id" in hits


def test_words_in_comments_are_not_evidence_but_identifiers_are():
    commented = "# a prior MFA import-cache failure, mfa_runtime cached main\nimport sys\n"
    assert "mfa" not in ENGINE.scoring_text("tests_v9/helper.py", commented, "other").hay
    code = "import mfa_runtime\nmfa_runtime.verify()\n"
    assert "mfa" in ENGINE.scoring_text("tests_v9/helper.py", code, "other").hay


def test_docstrings_stay_functional_evidence():
    """A docstring declares what a test is for; only comments and fixture data drop."""
    text = '"""Tenant isolation of the anomaly store under RLS."""\nimport sys\n'
    hay = ENGINE.scoring_text("tests_v9/test_x.py", text, "tests").hay
    assert "tenant isolation" in hay and "rls" in hay


def test_unparsable_python_keeps_the_raw_reading():
    reading = ENGINE.scoring_text("pkg/broken.py", "def (:\n  # MFA\n", "other")
    assert reading.reading == "raw" and "mfa" in reading.hay


def test_a_software_inventory_is_not_farm_inventory():
    text = "def build(out):\n    route_inventory = component_inventory(out)\n    return route_inventory\n"
    score, hits = _score(
        "FM-007",
        "Inventory and procurement",
        "scripts/diagnostics/build_main_inventory.py",
        text,
        "other",
    )
    assert score == 0 and not hits


def test_farm_inventory_in_context_still_binds():
    text = "def reorder(inventory):\n    return inventory.stock < inventory.reorder_level\n"
    score, hits = _score(
        "FM-007",
        "Inventory and procurement",
        "services/platform/routers/inventory.py",
        text,
        "backend",
    )
    assert score >= 8 and "path:inventory" in hits


_NETWORK_TOPOLOGY_TEST = "services/sahool-platform/tests/test_irrigation_network_topology.py"


def test_irrigation_graph_topology_is_not_field_geometry_evidence():
    text = (ROOT / _NETWORK_TOPOLOGY_TEST).read_text(encoding="utf-8")
    score, hits = _score("GIS-001", "Field geometry validation", _NETWORK_TOPOLOGY_TEST, text)
    assert score == 0 and not hits, "node identities and graph edges do not test field geometry"


@pytest.mark.parametrize(
    "rel",
    [
        "migrations/v59_boundary_topology_fn.sql",
        "frontend/src/components/maphub/drawing/topologyValidation.ts",
    ],
)
def test_field_geometry_topology_still_maps(rel):
    text = (ROOT / rel).read_text(encoding="utf-8")
    score, hits = _score("GIS-001", "Field geometry validation", rel, text, ENGINE.classify(rel))
    assert score >= 8 and "path:topology" in hits


@pytest.mark.parametrize(
    "text",
    [
        "# geometry polygon multipolygon postgis field boundary\n"
        "def test_topology(nodes):\n    assert check_topology(nodes)\n",
        "def test_topology():\n"
        '    payload = {"geometry": "Polygon", "context": ["multipolygon", "postgis", "field boundary"]}\n'
        "    assert check_topology(payload)\n",
        "def test_topology(geometryish, nonpolygon):\n"
        "    assert check_topology(geometryish, nonpolygon)\n",
    ],
    ids=["comment_only", "fixture_only", "partial_words"],
)
def test_python_topology_requires_functional_geometry_context(text):
    score, hits = _score(
        "GIS-001",
        "Field geometry validation",
        "tests_v9/geometry/test_network_topology.py",
        text,
    )
    assert score == 0 and not hits


def test_python_polygon_validation_is_functional_topology_evidence():
    text = "def test_topology(polygon):\n    assert validate_topology(polygon)\n"
    score, hits = _score("GIS-001", "Field geometry validation", "tests_v9/test_topology.py", text)
    assert score >= 8 and "path:topology" in hits


def test_explicit_geometry_capability_id_remains_a_static_link():
    text = 'def test_topology(result):\n    assert result.capability == "GIS-001"\n'
    score, hits = _score("GIS-001", "Field geometry validation", "tests_v9/test_topology.py", text)
    assert score == 20 and hits == ["explicit_id"]


def test_irrigation_graph_test_retains_its_real_import_dependencies():
    text = (ROOT / _NETWORK_TOPOLOGY_TEST).read_text(encoding="utf-8")
    found = ENGINE.extract_test_dependencies(
        _NETWORK_TOPOLOGY_TEST, text, ENGINE.repo_index(ENGINE._tracked_files())
    )
    assert _edges(found) == {
        ("services/sahool-platform/api/main.py", "import"),
        ("services/sahool-platform/api/routers/__init__.py", "import"),
        ("services/sahool-platform/api/routers/irrigation_network.py", "import"),
    }
    assert found["bounded"] is True and found["unresolved"] == []


# ── R3: proven test → source dependencies ───────────────────────────────────────────

_INDEX = ENGINE.repo_index(
    [
        "services/weather-service/gdd.py",
        "services/weather-service/tests/test_w.py",
        "services/guardrails-engine/main.py",
        "services/auth/main.py",
        "scripts/diagnostics/build_main_inventory.py",
        "tests_v9/service_module.py",
        "tests_v9/test_t.py",
        "docs/architecture/contract.json",
    ]
)


def _relations(rel: str, text: str):
    return ENGINE.extract_test_dependencies(rel, text, _INDEX)


def _edges(relations) -> set[tuple[str, str]]:
    return {(edge["source"], edge["kind"]) for edge in relations["edges"]}


def test_a_direct_import_is_an_import_edge():
    found = _relations(
        "services/weather-service/tests/test_w.py", "from gdd import accumulate_gdd\n"
    )
    assert _edges(found) == {("services/weather-service/gdd.py", "import")}
    assert found["bounded"] is True and found["unresolved"] == []


def test_reading_a_source_by_path_is_a_source_read_edge():
    text = (
        "import ast\nfrom pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n"
        'SOURCE = ROOT / "services/guardrails-engine/main.py"\n'
        "tree = ast.parse(SOURCE.read_text())\n"
    )
    assert _edges(_relations("tests_v9/test_t.py", text)) == {
        ("services/guardrails-engine/main.py", "source_read")
    }


def test_a_service_loader_resolves_to_the_service_main():
    text = (
        "import pathlib\nfrom tests_v9.service_module import load_service_main\n"
        "ROOT = pathlib.Path(__file__).resolve().parent.parent\n"
        '_DIR = str(ROOT / "services" / "auth")\n'
        'main = load_service_main(_DIR, required_attrs=("x",))\n'
    )
    found = _relations("tests_v9/test_t.py", text)
    assert ("services/auth/main.py", "loader") in _edges(found)
    assert ("tests_v9/service_module.py", "import") in _edges(found)
    # the shared harness has its own reads that are not analysed here
    assert found["bounded"] is False and "shared_test_helper" in found["unbounded_reasons"]


def test_a_local_helper_loader_is_resolved_through_its_literal_calls():
    text = (
        "import importlib.util\nfrom pathlib import Path\nROOT = Path(__file__).parents[1]\n"
        "def _load(rel, name):\n"
        "    spec = importlib.util.spec_from_file_location(name, ROOT / rel)\n"
        "    return spec\n"
        '_load("scripts/diagnostics/build_main_inventory.py", "inv")\n'
    )
    found = _relations("tests_v9/test_t.py", text)
    assert ("scripts/diagnostics/build_main_inventory.py", "loader") in _edges(found)
    assert found["unresolved"] == [] and found["bounded"] is True


def test_a_dynamic_relation_is_recorded_unresolved_never_guessed():
    text = "import importlib\ndef test_x(name):\n    importlib.import_module(name)\n"
    found = _relations("tests_v9/test_t.py", text)
    assert found["edges"] == []
    assert found["unresolved"] == [{"line": 3, "call": "import_module"}]
    assert found["bounded"] is False


def test_tree_wide_scans_and_data_reads_are_not_bounded():
    text = (
        "from pathlib import Path\nROOT = Path(__file__).parents[1]\n"
        'C = ROOT / "docs/architecture/contract.json"\n'
        "from gdd import x\n"
        'FILES = list(ROOT.rglob("*.py"))\n'
    )
    found = _relations("services/weather-service/tests/test_w.py", text)
    assert {"tree_wide_scan", "reads_repository_data_file"} <= set(found["unbounded_reasons"])


# ── R3 in the single engine: path-level selection, labels kept, floor kept ─────────

_REGISTRY = {
    "capabilities": [
        {
            "id": cid,
            "services": [],
            "tests": [],
            "apis": [],
            "evidence": [],
            "dependencies": [],
        }
        for cid in ("SEC-006", "DEC-003", "WX-006")
    ]
}


def _mapping(relations: list[dict]) -> dict:
    return {
        "capabilities": [
            {"capability_id": "SEC-006", "tests": [{"path": "tests_v9/test_token.py"}]},
            {
                "capability_id": "DEC-003",
                "backend": [{"path": "services/guard/main.py"}],
            },
            {"capability_id": "WX-006", "backend": [{"path": "services/wx/gdd.py"}]},
        ],
        "test_dependencies": relations,
    }


def _relation(test: str, source: str, kind: str, bounded: bool = True) -> dict:
    return {
        "test": test,
        "bounded": bounded,
        "unbounded_reasons": [] if bounded else ["tree_wide_scan"],
        "edges": [{"source": source, "kind": kind, "line": 1}],
        "unresolved": [],
    }


def _plan(snapshot, changed: list[str], tests: list[str]):
    result = GATE.impact(changed, snapshot)
    selected, floor = SELECTOR.select(
        snapshot, set(result["affected"]), tests, result["dependent_tests"]
    )
    return result, selected, floor


def test_a_labelled_test_is_selected_by_its_source_without_relabelling():
    relations = [_relation("tests_v9/test_token.py", "services/guard/main.py", "source_read")]
    snapshot = GATE.build_snapshot(_REGISTRY, _mapping(relations), None, root=None)
    assert snapshot.references["tests_v9/test_token.py"].capabilities == {"SEC-006"}
    result, selected, _ = _plan(snapshot, ["services/guard/main.py"], ["tests_v9/test_token.py"])
    assert result["direct"] == ["DEC-003"], "a dependency adds no capability to impact"
    assert selected["tests_v9/test_token.py"]["dependencies"] == [
        "dependency:source_read:services/guard/main.py"
    ]


def test_the_plan_records_a_dependency_selected_test_as_selected_with_its_edge():
    """The plan-evidence decision for an edge-selected test is ``selected``, reason = edge."""
    relations = [_relation("tests_v9/test_token.py", "services/guard/main.py", "source_read")]
    snapshot = GATE.build_snapshot(_REGISTRY, _mapping(relations), None, root=None)
    _, selected, floor = _plan(snapshot, ["services/guard/main.py"], ["tests_v9/test_token.py"])
    audit, counts, decisions = SELECTOR.decide(
        ["tests_v9/test_token.py"],
        selected,
        floor,
        mode="selected",
        percent=5,
        minimum=5,
        seed_material="head:base",
    )
    assert decisions["tests_v9/test_token.py"] == {
        "decision": "selected",
        "reasons": ["dependency:source_read:services/guard/main.py"],
    }
    assert audit == [] and counts["selected"] == 1


def test_without_the_edge_the_same_change_excludes_the_test():
    snapshot = GATE.build_snapshot(_REGISTRY, _mapping([]), None, root=None)
    _, selected, floor = _plan(snapshot, ["services/guard/main.py"], ["tests_v9/test_token.py"])
    assert "tests_v9/test_token.py" not in selected and "tests_v9/test_token.py" not in floor


def test_an_unlabelled_bounded_test_inherits_its_sources_capabilities():
    relations = [_relation("services/wx/tests/test_w.py", "services/wx/gdd.py", "import")]
    snapshot = GATE.build_snapshot(_REGISTRY, _mapping(relations), None, root=None)
    reference = snapshot.references["services/wx/tests/test_w.py"]
    assert reference.capabilities == {"WX-006"}
    assert reference.sources == {"mapping:dependency:import:services/wx/gdd.py"}


def test_an_unlabelled_unbounded_test_stays_in_the_floor():
    relations = [
        _relation("services/wx/tests/test_w.py", "services/wx/gdd.py", "import", bounded=False)
    ]
    snapshot = GATE.build_snapshot(_REGISTRY, _mapping(relations), None, root=None)
    _, selected, floor = _plan(snapshot, ["services/wx/gdd.py"], ["services/wx/tests/test_w.py"])
    assert floor == ["services/wx/tests/test_w.py"] and not selected


def test_snapshots_without_dependencies_still_load():
    snapshot = GATE.build_snapshot(_REGISTRY, {"capabilities": []}, None, root=None)
    assert snapshot.test_dependencies == {}
    merged = GATE.merge_snapshots(snapshot, snapshot)
    assert merged.test_dependencies == {}


# ── The seven reviewed events against the shipped map (counterfactual 2 inputs) ─────
#
# Inputs are each commit's changed paths minus the changed tests and minus the strict
# ``measured_on`` stamp paths (the review's second counterfactual; production policy
# escalates all seven on those stamps and stays unchanged). Only paths that can affect
# the plan are listed: sources, plus non-source paths kept for the escalation check.

_CASES = {
    "RTS-C01 fe4c7744d": (
        ["services/weather-service/open_meteo.py", "release/FILE_CHECKSUMS.sha256"],
        "services/weather-service/tests/test_missing_temperature_is_not_zero.py",
        "SELECTED",
        "dependency:import:services/weather-service/open_meteo.py",
    ),
    "RTS-C02 e55d50143": (
        [
            "services/weather-service/weather_runtime.py",
            "release/FILE_CHECKSUMS.sha256",
        ],
        "services/weather-service/tests/test_crop_stress_endpoints.py",
        "SELECTED",
        "dependency:import:services/weather-service/weather_runtime.py",
    ),
    "RTS-C03 69e9d447f": (
        [
            "scripts/diagnostics/build_main_inventory.py",
            "scripts/diagnostics/resolve_inventory_edges.py",
        ],
        "tests_v9/test_main_inventory_generator.py",
        "ESCALATED",
        "scripts/diagnostics/build_main_inventory.py is a source file",
    ),
    "RTS-C03 bcd8ad8ad": (
        ["scripts/diagnostics/resolve_inventory_edges.py"],
        "tests_v9/test_main_inventory_generator.py",
        "ESCALATED",
        "scripts/diagnostics/resolve_inventory_edges.py is a source file",
    ),
    "RTS-C04 944e566c4": (
        ["services/guardrails-engine/main.py", "release/FILE_CHECKSUMS.sha256"],
        "tests_v9/test_guardrails_service_token_ascii.py",
        "SELECTED",
        "dependency:source_read:services/guardrails-engine/main.py",
    ),
    "RTS-C05 18d5ef4fa": (
        ["tests_v9/service_module.py"],
        "tests_v9/test_tenant_provisioning.py",
        "ESCALATED",
        "tests_v9/service_module.py is a source file",
    ),
    "RTS-C06 95c5cc525": (
        ["services/guardrails-engine/main.py", "tests_v9/service_module.py"],
        "tests_v9/test_rs_anomaly_pg_isolation_integration.py",
        "ESCALATED",
        "tests_v9/service_module.py is a source file",
    ),
}


@pytest.fixture(scope="module")
def shipped():
    snapshot = GATE.current_snapshot(root=ROOT)
    return snapshot, SELECTOR.load_policy(), SELECTOR.discover_test_files(ROOT)


@pytest.mark.parametrize("case", sorted(_CASES))
def test_reviewed_event_keeps_its_expected_category(case, shipped):
    snapshot, policy, tests = shipped
    changed, test, expected, evidence = _CASES[case]
    result, selected, floor = _plan(snapshot, changed, tests)
    unbound = {p for p in changed if not SELECTOR._is_bound(snapshot, p)}
    reasons = SELECTOR.escalation_reasons(
        changed, policy, governance_wide=result["governance_wide"], unbound=unbound
    )
    if expected == "SELECTED":
        assert not reasons, reasons
        assert evidence in selected[test].get("dependencies", []), selected.get(test)
    else:
        assert any(reason.startswith(evidence) for reason in reasons), reasons


def test_reviewed_labels_are_preserved_not_rewritten(shipped):
    snapshot, _, _ = shipped
    caps = {path: ref.capabilities for path, ref in snapshot.references.items()}
    assert "SEC-006" in caps["tests_v9/test_guardrails_service_token_ascii.py"]
    assert "DEC-003" not in caps["tests_v9/test_guardrails_service_token_ascii.py"]
    assert (
        "WX-006" in caps["services/weather-service/tests/test_missing_temperature_is_not_zero.py"]
    )
    assert "FM-001" in caps["tests_v9/test_tenant_provisioning.py"]
    assert "SEC-001" in caps["tests_v9/test_rs_anomaly_pg_isolation_integration.py"]
    # the fabricated fixture row and the software inventory no longer bind
    assert "tests_v9/test_main_inventory_generator.py" not in caps
    assert "scripts/diagnostics/build_main_inventory.py" not in caps
    assert "tests_v9/service_module.py" not in caps


def test_functional_text_is_identical_across_python_tokenizers():
    """PEP 701 (3.12) splits an f-string into FSTRING_START/MIDDLE/END plus expression
    tokens; 3.11 emits one STRING. CI regenerates on 3.12 and local runs on 3.11, so the
    functional text must fold each f-string back into one token spanning its exact source,
    or the committed map drifts on one of them (seen on #1361 at 84a62ad28)."""
    source = 'x = f"a{b!r:>{w}}c{f\'{d}\'}"  # comment\nrows = [{"id": f"FM-{i}"}, "NDVI"]\n'
    assert ENGINE.python_functional_text(source, fixture_data=False) == (
        'x = f"a{b!r:>{w}}c{f\'{d}\'}" \n rows = [ { "id" : f"FM-{i}" } , "NDVI" ] \n '
    )
    # A fixture f-string inside a literal is dropped like any fixture string.
    assert ENGINE.python_functional_text(source, fixture_data=True) == (
        "x = f\"a{b!r:>{w}}c{f'{d}'}\" \n rows = [ { : } , ] \n "
    )


def test_pytest_platform_imports_require_tracked_bootstrap_and_stay_unbounded():
    bootstrap = (ROOT / "conftest.py").read_text(encoding="utf-8")
    files = [
        "conftest.py",
        "services/sahool-platform/api/__init__.py",
        "services/sahool-platform/api/weather.py",
        "tests_v9/test_usage.py",
    ]

    def scan(paths, source):
        index = ENGINE.repo_index(paths, bootstrap=source)
        return ENGINE.extract_test_dependencies(
            "tests_v9/test_usage.py", "from api import weather", index
        )

    found = scan(files, bootstrap)
    assert found["unresolved"] == [] and not found["bounded"]
    assert {e["source"] for e in found["edges"]} == set(files[:-1])
    assert scan(files[1:], bootstrap)["unresolved"]
    assert scan(files, bootstrap.replace("sys.path.insert", "other.insert"))["unresolved"]
    assert scan(files, "broken (")["unresolved"]
    local = scan([*files, "tests_v9/api/__init__.py"], bootstrap)
    assert {e["source"] for e in local["edges"]} == {"tests_v9/api/__init__.py"}


@pytest.mark.parametrize(
    "base", ["Path(__file__).resolve().parents[1]", "Path(__file__).parent.parent"]
)
def test_loader_location_resolves_named_service_path_without_narrowing_selection(base):
    src = f"""ROOT = {base}
SERVICE = ROOT / "services" / "weather-service"
spec = spec_from_file_location("wx", location=SERVICE / "gdd.py")
"""
    result = ENGINE.extract_test_dependencies("tests_v9/test_t.py", src, _INDEX)
    assert ("services/weather-service/gdd.py", "loader") in _edges(result)
    assert not result["bounded"] and not result["unresolved"]


@pytest.mark.parametrize("extra", ["SERVICE = other", "def f(SERVICE): pass", "del SERVICE"])
def test_loader_does_not_infer_shadowed_service_paths(extra):
    src = f"""ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "services" / "weather-service"
{extra}
spec = spec_from_file_location("wx", SERVICE / "gdd.py")
"""
    result = ENGINE.extract_test_dependencies("tests_v9/test_t.py", src, _INDEX)
    assert result["unresolved"] == [{"line": 4, "call": "spec_from_file_location"}]


@pytest.mark.parametrize(
    "expr",
    [
        "Path(__file__).with_name('gdd.py')",
        "os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'weather-service', 'gdd.py')",
        "os.path.join(os.path.dirname(__file__), '..', 'weather-service', 'gdd.py')",
    ],
)
def test_sibling_loader_retains_floor(expr):
    result = _relations(
        "services/weather-service/test_x.py", f"spec_from_file_location('m', {expr})"
    )
    assert not result["bounded"] and not result["unresolved"]
    assert ("services/weather-service/gdd.py", "loader") in _edges(result)


@pytest.mark.parametrize(
    "tail", ["'/tmp/gdd.py'", "src", "'../../../services/weather-service/gdd.py'"]
)
def test_untrusted_or_untracked_loader_paths_remain_unknown(tail):
    result = _relations(
        "tests_v9/test_t.py",
        f"spec_from_file_location('m', os.path.join(os.path.dirname(__file__), {tail}))",
    )
    assert result["unresolved"]


def test_namespace_package_requires_all_imported_children():
    idx = ENGINE.repo_index(["tools/eo/run.py", "tools/eo/stac.py", "tools/__init__.py"])

    def scan(names):
        return ENGINE.extract_test_dependencies(
            "tests/test_x.py", "from tools.eo import " + names, idx
        )

    good = scan("run, stac")
    assert not good["bounded"] and not good["unresolved"]
    assert {e["source"] for e in good["edges"]} == {
        "tools/eo/run.py",
        "tools/eo/stac.py",
    }
    assert scan("run, unknown")["unresolved"]
    assert scan("*")["unresolved"]


def test_dynamic_router_import_requires_matching_loop_and_package():
    idx = ENGINE.repo_index(
        [
            "services/w/routers/a.py",
            "services/w/routers/nested/b.py",
            "services/w/routers/__init__.py",
        ]
    )
    source = """D = Path(__file__).parent / 'routers'
for f in sorted(D.glob('*.py')):
    if f.name == '__init__.py':
        continue
    mod = importlib.import_module(f'routers.{f.stem}')
"""

    def scan(s):
        return ENGINE.extract_test_dependencies("services/w/test_w.py", s, idx)

    good = scan(source)
    assert not good["bounded"] and not good["unresolved"]
    assert ("services/w/routers/a.py", "import") in _edges(good)
    assert ("services/w/routers/nested/b.py", "import") not in _edges(good)
    for bad in [
        source.replace("routers.", "other."),
        source.replace("f.stem", "x.stem"),
        source.replace("D.glob", "D.rglob"),
        source.replace("    mod", "    f = other\n    mod"),
    ]:
        assert scan(bad)["unresolved"]


def test_explicit_import_directory_is_scoped_and_ordered():
    src = """ROOT = Path(__file__).resolve().parents[1]
D = os.path.join(os.path.dirname(__file__), '..', 'services', 'weather-service')
def check():
    sys.path.insert(0, str(D))
    import gdd
"""
    good = _relations("tests_v9/test_t.py", src)
    assert ("services/weather-service/gdd.py", "import") in _edges(good)
    assert not good["unresolved"] and not good["bounded"]
    for bad in [
        src.replace("    import gdd", "def other():\n    import gdd"),
        src.replace("    sys.", "    import gdd\n    sys."),
        src.replace("sys.path", "plugin.path"),
    ]:
        assert _relations("tests_v9/test_t.py", bad)["unresolved"]


def test_local_path_helper_folds_only_tracked_literal_calls():
    src = """ROOT = Path(__file__).resolve().parents[1]
def load(name, ignore=None):
    path = ROOT / 'services' / 'weather-service' / f'{name}.py'
    return spec_from_file_location('module', path)
load(name='gdd')
"""
    found = _relations("tests_v9/test_t.py", src)
    assert ("services/weather-service/gdd.py", "loader") in _edges(found)
    assert not found["bounded"] and not found["unresolved"]
    for other in [
        "load(dynamic)",
        "load('missing')",
        "load(**kwargs)",
        "alias = load",
        "load = other",
    ]:
        assert _relations("tests_v9/test_t.py", src + other)["unresolved"]
    assert _relations(
        "tests_v9/test_t.py",
        src.replace("    return", "    path = unknown\n    return"),
    )["unresolved"]


def test_local_path_assignments_are_specific_to_the_enclosing_test():
    src = """def test_a():
    directory = Path(__file__).parents[1] / "services" / "weather-service"
    spec_from_file_location("x", directory / "gdd.py")
def test_b():
    directory = unknown
    spec_from_file_location("y", directory / "gdd.py")
"""
    found = _relations("tests_v9/test_t.py", src)
    assert ("services/weather-service/gdd.py", "loader") in _edges(found)
    assert found["unresolved"] == [{"line": 6, "call": "spec_from_file_location"}]


def test_import_helper_records_explicit_external_names_and_rejects_mixed_calls():
    src = """def _require(module):
    return importlib.import_module(module)
_require("httpx")
_require("fastapi")
"""
    found = _relations("tests_v9/test_t.py", src)
    assert found["external_imports"] == ["fastapi", "httpx"]
    assert not found["bounded"] and not found["unresolved"] and not found["edges"]
    for other in [
        "_require(dynamic)",
        "_require('gdd')",
        "_require('.local')",
        "callback = _require",
    ]:
        assert _relations("tests_v9/test_t.py", src + other)["unresolved"]


def test_guarded_path_import_requires_matching_condition_and_scope():
    text = """import os, sys
d = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'services', 'weather-service'))
if d not in sys.path:
    sys.path.insert(0,d)
import gdd
"""
    result = _relations("tests_v9/test_t.py", text)
    assert ("services/weather-service/gdd.py", "import") in _edges(result)
    assert not result["bounded"]
    assert _relations("tests_v9/test_t.py", text.replace("if d ", "if other "))["unresolved"]


def test_path_arguments_do_not_guess_a_missing_target():
    src = """import pathlib
ROOT=pathlib.Path(__file__).resolve().parents[1]
def load(path):
    return spec_from_file_location('x', path)
load(ROOT / 'services' / 'weather-service' / 'gdd.py')
"""
    found = _relations("tests_v9/test_t.py", src)
    assert ("services/weather-service/gdd.py", "loader") in _edges(found)
    assert _relations("tests_v9/test_t.py", src + "load(unknown)")["unresolved"]


def test_checked_module_needs_import_and_exact_tracked_target():
    prefix = "from tests_v9.service_module import import_repo_module\n"
    body = "import_repo_module('gdd', 'services/weather-service/gdd.py')"
    found = _relations("tests_v9/test_t.py", prefix + body)
    assert ("services/weather-service/gdd.py", "import") in _edges(found)
    assert not found["bounded"] and not found["unresolved"]
    for bad in [
        body,
        prefix + "import_repo_module=other\n" + body,
        prefix + body.replace("'gdd'", "'wrong'"),
        prefix + body.replace("gdd.py", "missing.py"),
    ]:
        assert _relations("tests_v9/test_t.py", bad)["unresolved"]


def test_finite_imports_require_complete_and_unambiguous_rows():
    txt = """@pytest.mark.parametrize(('kind','arg'), [('gdd', 0)])
def test_read(kind,arg):
    importlib.import_module(kind)
"""
    rel = "services/weather-service/tests/test_w.py"
    found = _relations(rel, txt)
    assert ("services/weather-service/gdd.py", "import") in _edges(found)
    assert not found["bounded"] and not found["unresolved"]
    for invalid in [
        txt.replace("0)]", "0),('absent',1)]"),
        txt.replace("0)]", "0),(dynamic,1)]"),
        txt.replace("    importlib", "    kind=other\n    importlib"),
    ]:
        assert _relations(rel, invalid)["unresolved"]
    index = ENGINE.repo_index([*_INDEX.files, "gdd.py"])
    assert ENGINE.extract_test_dependencies(rel, txt, index)["unresolved"]


def test_loop_paths_and_literal_defaults_retain_dynamic_floor():
    txt = """ROOT=Path(__file__).parents[1]
def load(folder,name="gdd"):
    return spec_from_file_location('x',ROOT/'services'/folder/f'{name}.py')
load('weather-service')
load('auth','main')
"""
    found = _relations("tests_v9/test_t.py", txt)
    assert not found["bounded"] and not found["unresolved"]
    assert {e["source"] for e in found["edges"] if e["kind"] == "loader"} == {
        "services/weather-service/gdd.py",
        "services/auth/main.py",
    }
    assert _relations("tests_v9/test_t.py", txt + "load('auth',unknown)")["unresolved"]
    loop = """ROOT=Path(__file__).parents[1]
def test_location():
    for name in ('gdd',):
        spec_from_file_location('x',ROOT/'services/weather-service'/(name+'.py'))
"""
    assert not _relations("tests_v9/test_t.py", loop)["unresolved"]
    assert _relations("tests_v9/test_t.py", loop.replace("'gdd',", "'gdd',runtime"))["unresolved"]


def test_imported_module_file_must_not_be_shadowed():
    src = """from services.auth import main
runpy.run_path(str(Path(main.__file__)))
"""
    found = _relations("tests_v9/test_t.py", src)
    assert ("services/auth/main.py", "loader") in _edges(found)
    assert not found["bounded"] and not found["unresolved"]
    assert _relations("tests_v9/test_t.py", src + "main=unknown")["unresolved"]


def _finite_paths(body):
    index = ENGINE.repo_index(["svc/a.py", "svc/b.py"])
    result = ENGINE.extract_test_dependencies(
        "tests/test_import.py",
        "ROOT = Path(__file__).resolve().parents[1]\n" + body,
        index,
    )
    assert not result["bounded"]
    return {e["source"] for e in result["edges"] if e["kind"] == "loader"}, result["unresolved"]


def test_caller_local_root_is_single_assignment():
    body = """
def _read(rel):
    spec_from_file_location('test', ROOT / rel)
def test_case():
    folder = 'svc'
    _read(f'{folder}/a.py')
"""
    assert _finite_paths(body) == ({"svc/a.py"}, [])
    assert _finite_paths(body.replace("    _read(", "    folder = choose()\n    _read("))[1]


def test_both_conditional_filenames_must_exist():
    body = """
def test_case(flag):
    root = ROOT / 'svc'
    name = 'a' if flag else 'b'
    spec_from_file_location('test', root / f'{name}.py')
"""
    assert _finite_paths(body) == ({"svc/a.py", "svc/b.py"}, [])
    assert _finite_paths(body.replace("else 'b'", "else 'missing'"))[1]


def test_dependency_dictionary_is_exhaustive_or_unresolved():
    body = """
def _read(*, deps=None):
    for alias, location in (deps or {}).items():
        spec_from_file_location(alias, location)
_read(deps={'a': ROOT / 'svc/a.py', 'b': ROOT / 'svc/b.py'})
"""
    assert _finite_paths(body) == ({"svc/a.py", "svc/b.py"}, [])
    for extra in (
        "_read(deps=unknown)",
        "_read(**kwargs)",
        "_read(deps={'c': runtime()})",
    ):
        assert _finite_paths(body + extra)[1]


def test_loop_local_filename_is_resolved_for_every_item():
    body = """
def test_case():
    for name in ('a', 'b'):
        file = ROOT / 'svc' / (name + '.py')
        spec_from_file_location(name, file)
"""
    assert _finite_paths(body) == ({"svc/a.py", "svc/b.py"}, [])
    assert _finite_paths(body.replace("'b'", "runtime()"))[1]


def test_literal_vocabulary_matches_independent_nonoverlap_and_prefixes():
    vocabulary = {"a", "aba", "ab", "bab", "soil", "soil profile", "ps-001", "ops-001"}
    matcher = ENGINE._LiteralVocabulary(vocabulary)
    text = "ababa soil profile soiling ops-001ps-001"
    assert matcher.counts(text) == {term: text.count(term) for term in vocabulary if term in text}
    assert matcher.present(text) == {term for term in vocabulary if term in text}
    assert ENGINE._LiteralVocabulary(set()).counts(text) == {}
    assert ENGINE._LiteralVocabulary(set()).present(text) == set()


def test_indexed_module_walk_preserves_order_identity_and_dump():
    import ast

    tree = ast.parse('foo = ["one", "two"]\nimport pathlib\nprint(foo)')
    original = list(ast.walk(tree))
    before = ast.dump(tree)
    ENGINE._index_module_tree(tree)
    assert list(ENGINE._walk(tree)) == original
    assert ast.dump(tree) == before


def test_spawn_workers_preserve_file_order_and_exact_results(tmp_path):
    """The CLI pool has a single ordered reducer, including unreadable paths."""
    import subprocess

    root = tmp_path
    source = root / "pkg" / "farm.py"
    source.parent.mkdir()
    source.write_text("def irrigation_schedule():\n    return 'IRR-001'\n", encoding="utf-8")
    test = root / "tests_v9" / "test_farm.py"
    test.parent.mkdir()
    test.write_text("from pkg import farm\ndef test_farm():\n    assert farm\n", encoding="utf-8")
    notes = root / "notes.md"
    notes.write_text("IRR-001 irrigation schedule", encoding="utf-8")
    code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import capability_mapping_engine as engine
root = Path(sys.argv[2])
engine.ROOT = root
paths = [root / p for p in ("notes.md", "pkg/farm.py", "missing.py", "tests_v9/test_farm.py")]
index = engine.repo_index(p.relative_to(root).as_posix() for p in paths)
caps = {"IRR-001": {"title": {"en": "Irrigation schedule"}}}
serial = list(engine._scan_files(paths, index, caps, 1))
parallel = list(engine._scan_files(paths, index, caps, 2))
assert serial == parallel
assert [r[0] for r in parallel] == [p.relative_to(root).as_posix() for p in paths]
assert parallel[2][2] is None
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(ROOT / "scripts" / "ci"), str(root)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("end", ["os._exit, (9,)", "int, (9,)"], ids=["dies", "raises"])
@pytest.mark.parametrize("mode", ["--generate", "--check"])
def test_a_lost_worker_ends_the_command_without_an_answer(end, mode):
    """Neither a partial mapping is written nor a green check printed."""
    import subprocess

    code = f"""
import os, sys
sys.path.insert(0, sys.argv[1])
import capability_mapping_engine as engine

class Poison:  # unpickled by the worker only
    def __reduce__(self):
        return {end}

engine.iter_files = lambda: iter([engine.ROOT / "AGENTS.md", Poison(), Poison()])
engine.os.sched_getaffinity = lambda _pid: {{0, 1}}
engine.write_outputs = engine.check_outputs = lambda _data: print("ANSWERED") or True
raise SystemExit(engine.main([sys.argv[2]]))
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(ROOT / "scripts" / "ci"), mode],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert result.returncode not in (0, 2), result.stdout + result.stderr
    assert "ANSWERED" not in result.stdout and "capability_mapping_ok" not in result.stdout
    assert ("BrokenProcessPool" in result.stderr) is ("_exit" in end), result.stderr[-900:]
