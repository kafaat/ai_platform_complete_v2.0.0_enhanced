import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "architecture_graph", ROOT / "scripts/ci/architecture_graph.py"
)
MOD = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MOD)


def test_architecture_graph_is_deterministic_and_nonempty():
    first = MOD.build()
    second = MOD.build()
    assert first == second
    assert first["summary"]["nodes"] > 0
    assert first["summary"]["edges"] > 0


def test_edges_reference_existing_nodes_and_no_self_edges():
    graph = MOD.build()
    nodes = {n["id"] for n in graph["nodes"]}
    for edge in graph["edges"]:
        assert edge["source"] in nodes
        assert edge["target"] in nodes
        assert edge["source"] != edge["target"]
        assert (ROOT / edge["evidence"]).exists()


def test_legal_erp_bridge_name_is_canonical():
    graph = MOD.build()
    nodes = {n["id"] for n in graph["nodes"]}
    assert "odoo-bridge" not in nodes


def test_shared_contract_is_not_an_owner_call_but_real_cycles_remain(tmp_path, monkeypatch):
    monkeypatch.setattr(MOD, "ROOT", tmp_path)
    nodes = {name: {"paths": [name]} for name in ("alpha-service", "beta-service")}
    for name in nodes:
        (tmp_path / name).mkdir()
    consumer = tmp_path / "alpha-service" / "main.py"
    consumer.write_text("from shared.contracts.beta import Plan\n", encoding="utf-8")
    (tmp_path / "beta-service" / "main.py").write_text(
        "import alpha_service.client\n", encoding="utf-8"
    )
    edges = MOD.python_edges(nodes)
    assert sorted(e["kind"] for e in edges) == ["code-reference", "shared-contract"]
    assert MOD.scc(list(nodes), edges) == []
    for line in ("import beta.client", "import beta_service.api", "url = 'BETA_SERVICE_URL'"):
        consumer.write_text(
            "from shared.contracts.beta import Plan\n" + line + "\n", encoding="utf-8"
        )
        assert MOD.scc(list(nodes), MOD.python_edges(nodes)) == [sorted(nodes)]


def test_shared_contract_edge_names_only_the_contract_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(MOD, "ROOT", tmp_path)
    nodes = {name: {"paths": [name]} for name in ("alpha-service", "beta-service", "gamma")}
    for name in nodes:
        (tmp_path / name).mkdir()
    (tmp_path / "alpha-service" / "main.py").write_text(
        "from shared.contracts.beta import Plan\n", encoding="utf-8"
    )
    edges = MOD.python_edges(nodes)
    assert [(e["source"], e["target"], e["kind"]) for e in edges] == [
        ("alpha-service", "beta-service", "shared-contract")
    ]
