"""Importing a shared contract is not a dependency on the service that shares its name (ADR-0043).

`from shared.contracts.soil import ...` names the soil contract package; it calls nothing in
soil-service. Before ADR-0043 the scanner matched the word `soil` in that import path and drew
decision-service -> soil-service, so a real soil-service -> decision-service call read as a cycle.
A real dependency still shows: importing the service's own module, or naming its *_URL / *_HOST.
"""

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]


def _graph(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "shared_contract_graph", ROOT / "scripts/ci/architecture_graph.py"
    )
    graph = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(graph)
    monkeypatch.setattr(graph, "ROOT", tmp_path)
    monkeypatch.setattr(graph, "SERVICE_DIRS", [tmp_path / "services"])
    for name in ("soil-service", "decision-service"):
        (tmp_path / "services" / name).mkdir(parents=True)
        (tmp_path / "services" / name / "main.py").write_text("", encoding="utf-8")
    return graph


def _edges(graph, source: str) -> set[tuple[str, str]]:
    (graph.ROOT / "services" / "decision-service" / "caller.py").write_text(
        source, encoding="utf-8"
    )
    return {(e["source"], e["target"]) for e in graph.python_edges(graph.service_nodes())}


@pytest.mark.parametrize(
    "source",
    [
        "from shared.contracts.soil import validate_soil_use\n",
        "import shared.contracts.soil\n",
        "from shared.contracts import soil\n",
    ],
)
def test_a_shared_contract_import_is_no_service_edge(tmp_path, monkeypatch, source):
    graph = _graph(tmp_path, monkeypatch)
    assert ("decision-service", "soil-service") not in _edges(graph, source)


@pytest.mark.parametrize(
    "source",
    [
        "import soil_service.client\n",
        "from soil.client import read\n",
        'import os\nURL = os.environ["SOIL_SERVICE_URL"]\n',
    ],
)
def test_a_real_reference_is_still_an_edge(tmp_path, monkeypatch, source):
    graph = _graph(tmp_path, monkeypatch)
    assert ("decision-service", "soil-service") in _edges(graph, source)


def test_the_tree_keeps_no_edge_that_only_a_shared_import_drew():
    """Every soil-service edge in the generated graph comes from a real reference."""
    import csv

    rows = list(
        csv.DictReader(
            (ROOT / "architecture/generated/architecture_edges.csv").open(encoding="utf-8")
        )
    )
    for row in rows:
        if row["target"] != "soil-service" or row["kind"] != "code-reference":
            continue
        text = (ROOT / row["evidence"]).read_text(encoding="utf-8")
        assert (
            "SOIL_SERVICE_URL" in text or "SOIL_SERVICE_HOST" in text or "soil_service" in text
        ), f"{row['evidence']} draws an edge to soil-service without naming it: {row}"
