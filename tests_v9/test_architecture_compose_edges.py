"""A Compose condition and a service property are not graph dependencies."""

import importlib.util
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]


def test_only_list_or_mapping_dependencies_become_edges(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "compose_graph", ROOT / "scripts/ci/architecture_graph.py"
    )
    graph = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(graph)
    monkeypatch.setattr(graph, "ROOT", tmp_path)
    (tmp_path / "docker-compose.yml").write_text(
        """services:
  api:
    depends_on:
      db:
        condition: service_healthy
        restart: true
    environment:
      DATABASE_URL: synthetic
    volumes:
      - data:/data
  worker:
    depends_on: [api]
volumes:
  data:
    driver: local
""",
        encoding="utf-8",
    )
    nodes = {}
    edges = graph.compose_edges(nodes)
    assert {(x["source"], x["target"]) for x in edges} == {("api", "db"), ("worker", "api")}
    assert set(nodes) == {"api", "db", "worker"}


def test_test_only_imports_do_not_create_runtime_dependencies(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "python_graph", ROOT / "scripts/ci/architecture_graph.py"
    )
    graph = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(graph)
    monkeypatch.setattr(graph, "ROOT", tmp_path)
    service = tmp_path / "services/platform"
    (service / "tests").mkdir(parents=True)
    (service / "tests/test_fake.py").write_text("import frontend.fixture\n", encoding="utf-8")
    (service / "test_local.py").write_text("import frontend.fixture\n", encoding="utf-8")
    (service / "app.py").write_text("import auth.runtime\n", encoding="utf-8")
    nodes = {
        "platform": {"paths": ["services/platform"]},
        "auth": {"paths": []},
        "frontend": {"paths": []},
    }
    edges = graph.python_edges(nodes)
    assert [(x["source"], x["target"], x["evidence"]) for x in edges] == [
        ("platform", "auth", "services/platform/app.py")
    ]


@pytest.mark.parametrize(
    "relative", ["docker-compose.tags.yml", "frontend/docker-compose.tags.yml"]
)
def test_compose_merge_tags_keep_only_declared_edges_and_evidence(tmp_path, monkeypatch, relative):
    spec = importlib.util.spec_from_file_location(
        "tagged_compose_graph", ROOT / "scripts/ci/architecture_graph.py"
    )
    graph = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(graph)
    monkeypatch.setattr(graph, "ROOT", tmp_path)
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        """services:
  api:
    depends_on: !override
      db:
        condition: service_healthy
        restart: true
    container_name: !reset null
    ports: !reset []
    environment: {GHOST: synthetic}
  worker:
    depends_on: !override [api]
    volumes: !reset []
volumes:
  data: {driver: local}
""",
        encoding="utf-8",
    )
    nodes = {}
    edges = graph.compose_edges(nodes)
    assert edges == [
        {"source": "api", "target": "db", "kind": "compose-depends-on", "evidence": relative},
        {"source": "worker", "target": "api", "kind": "compose-depends-on", "evidence": relative},
    ]
    assert set(nodes) == {"api", "db", "worker"}
    assert graph.compose_edges({}) == edges


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("services: {api: !unknown {}}\n", yaml.constructor.ConstructorError),
        (
            "services: {api: !!python/object/apply:builtins.dict []}\n",
            yaml.constructor.ConstructorError,
        ),
        ("services:\n  api: {depends_on: [db]}\n  api: {depends_on: [ghost]}\n", ValueError),
    ],
)
def test_rejected_compose_tags_or_duplicate_keys_do_not_disappear(
    tmp_path, monkeypatch, text, error
):
    spec = importlib.util.spec_from_file_location(
        "invalid_compose_graph", ROOT / "scripts/ci/architecture_graph.py"
    )
    graph = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(graph)
    monkeypatch.setattr(graph, "ROOT", tmp_path)
    (tmp_path / "docker-compose.invalid.yml").write_text(text, encoding="utf-8")
    with pytest.raises(error):
        graph.compose_edges({})
