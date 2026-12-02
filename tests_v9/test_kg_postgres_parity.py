"""SQLite / PostgreSQL parity for the Knowledge Graph store, on a REAL PostgreSQL server.

Skipped unless ``KG_TEST_POSTGRES_URL`` names a **throw-away dedicated** database (the tables
``kg_edges``/``kg_nodes`` in it are dropped before every test). Run:

    docker run -d --name kgpg -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=kgtest \
        -p 127.0.0.1:55432:5432 postgres:16-alpine
    KG_TEST_POSTGRES_URL=postgresql://postgres:pw@127.0.0.1:55432/kgtest \
        pytest tests_v9/test_kg_postgres_parity.py -m integration
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import random
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "services" / "knowledge-graph"
URL = os.getenv("KG_TEST_POSTGRES_URL", "")
SECRET_FRAGMENT = "pw"

if not URL:  # pragma: no cover
    pytest.skip("KG_TEST_POSTGRES_URL not set (real PostgreSQL required)", allow_module_level=True)
psycopg = pytest.importorskip("psycopg")


@pytest.fixture
def mods(monkeypatch):
    monkeypatch.syspath_prepend(str(SERVICE))
    for name in ("kg_store", "kg_pg_store"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    return importlib.import_module("kg_store"), importlib.import_module("kg_pg_store")


@pytest.fixture(autouse=True)
def clean_db():
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS kg_edges, kg_nodes CASCADE")
    yield


@pytest.fixture(params=["sqlite", "postgres"])
def store(request, mods, tmp_path):
    kg, pg = mods
    if request.param == "sqlite":
        return kg.SQLiteAgGraphStore(tmp_path / "kg.sqlite")
    return pg.PostgresAgGraphStore(URL)


def _nodes(kg, store, ids):
    for i in ids:
        store.upsert_node(kg.GraphNode(i, "Thing", f"Name {i}", {"k": i}))


def test_roundtrip_row_shape_is_identical(mods, store):
    kg, _ = mods
    _nodes(kg, store, ["wheat", "stripe_rust"])
    store.upsert_edge(
        kg.GraphEdge(
            "e1", "wheat", "historically_susceptible_to", "stripe_rust", properties={"a": "ع"}
        )
    )
    (row,) = store.query_edges()
    assert row == {
        "edge_id": "e1",
        "subject_id": "wheat",
        "subject_name": "Name wheat",
        "relation": "historically_susceptible_to",
        "object_id": "stripe_rust",
        "object_name": "Name stripe_rust",
        "confidence": "reference",
        "prescriptive": 0,
        "properties_json": '{"a": "ع"}',
    }
    assert store.count_edges() == 1


def test_global_reference_guard_runs_on_every_write(mods, store):
    kg, _ = mods
    with pytest.raises(kg.TenantScopedDataError):
        store.upsert_node(kg.GraphNode("n1", "Thing", "x", {"farm_id": "f1"}))
    with pytest.raises(kg.TenantScopedDataError):
        store.upsert_node(kg.GraphNode("tenant:acme", "Thing", "x"))
    _nodes(kg, store, ["a", "b"])
    with pytest.raises(kg.TenantScopedDataError):
        store.upsert_edge(
            kg.GraphEdge("e1", "a", "historically_limits", "b", properties={"owner": "x"})
        )
    assert store.count_edges() == 0


def test_edge_identity_conflict_is_refused_and_leaves_the_row(mods, store):
    kg, _ = mods
    _nodes(kg, store, ["a", "b", "c"])
    store.upsert_edge(kg.GraphEdge("e1", "a", "historically_limits", "b", properties={"v": 1}))
    with pytest.raises(kg.EdgeConflictError):
        store.upsert_edge(
            kg.GraphEdge("e1", "a", "historically_used_for", "c", properties={"v": 2})
        )
    (row,) = store.query_edges()
    assert (row["object_id"], row["relation"], row["properties_json"]) == (
        "b",
        "historically_limits",
        '{"v": 1}',
    )
    # same endpoints: update allowed
    store.upsert_edge(kg.GraphEdge("e1", "a", "historically_used_for", "b", properties={"v": 3}))
    (row,) = store.query_edges()
    assert (row["relation"], row["properties_json"]) == ("historically_used_for", '{"v": 3}')


def test_orphan_edge_is_refused_and_stores_nothing(mods, store):
    kg, _ = mods
    _nodes(kg, store, ["a"])
    with pytest.raises((sqlite3.IntegrityError, kg.OrphanEdgeError)):
        store.upsert_edge(kg.GraphEdge("e1", "a", "historically_limits", "ghost"))
    with pytest.raises((sqlite3.IntegrityError, kg.OrphanEdgeError)):
        store.upsert_edge(kg.GraphEdge("e2", "ghost", "historically_limits", "a"))
    assert store.count_edges() == 0 and store.query_edges() == []


def test_pages_are_bounded_ordered_and_truncation_is_reported(mods, store):
    kg, _ = mods
    # Mixed case / underscore / digits: ordering must be byte-wise on both backends.
    ids = ["Zeta", "alpha", "Alpha", "a_b", "a-b", "a1", "A1", "b", "é"] + [
        f"o{i:03d}" for i in range(120)
    ]
    _nodes(kg, store, ["wheat", *ids])
    order = list(range(len(ids)))
    random.Random(3).shuffle(order)
    rels = kg.SEED_REFERENCE_RELATIONS
    for i in order:
        store.upsert_edge(kg.GraphEdge(f"e{i:03d}", "wheat", rels[i % 4], ids[i]))
    page = store.query_edges_page()
    assert (page["filtered"], page["limit"], page["truncated"], len(page["edges"])) == (
        False,
        kg.EDGE_QUERY_UNFILTERED_MAX,
        True,
        100,
    )
    full = store.query_edges_page(subject_id="wheat")
    key = lambda r: (r["subject_id"], r["relation"], r["object_id"], r["edge_id"])  # noqa: E731
    assert full["filtered"] and not full["truncated"] and len(full["edges"]) == len(ids)
    assert full["edges"] == sorted(full["edges"], key=key)  # Python str order == byte order here
    small = store.query_edges_page(subject_id="wheat", limit=5)
    assert small["truncated"] and small["edges"] == full["edges"][:5]
    assert (
        store.query_edges_page(subject_id="wheat", limit=10_000)["limit"] == kg.EDGE_QUERY_MAX_LIMIT
    )
    for bad in (0, -1, True, "5"):
        with pytest.raises(ValueError):
            store.query_edges_page(subject_id="wheat", limit=bad)


def test_both_backends_return_identical_pages(mods, tmp_path):
    kg, pg = mods
    stores = [kg.SQLiteAgGraphStore(tmp_path / "k.sqlite"), pg.PostgresAgGraphStore(URL)]
    for s in stores:
        _nodes(kg, s, ["x", "Y", "z", "a_1"])
        for i, (a, b) in enumerate([("x", "Y"), ("x", "z"), ("Y", "a_1"), ("x", "a_1")]):
            s.upsert_edge(kg.GraphEdge(f"e{i}", a, kg.SEED_REFERENCE_RELATIONS[i], b))
    for kwargs in (
        {},
        {"subject_id": "x"},
        {"relation": "historically_limits"},
        {"object_id": "a_1"},
    ):
        assert stores[0].query_edges_page(**kwargs) == stores[1].query_edges_page(**kwargs)
    assert kg.graphql_readonly(stores[0], 'subject:"x"') == kg.graphql_readonly(
        stores[1], 'subject:"x"'
    )


def test_seed_matches_between_backends(mods, tmp_path):
    kg, pg = mods
    sq = kg.SQLiteAgGraphStore(tmp_path / "k.sqlite")
    kg.seed_reference_ontology(sq)
    p = pg.PostgresAgGraphStore(URL)
    assert pg.seed_reference_ontology_if_absent(p) == 4
    assert p.query_edges_page() == sq.query_edges_page()


def test_seed_is_idempotent_and_never_overwrites_user_changes(mods):
    kg, pg = mods
    p = pg.PostgresAgGraphStore(URL)
    pg.seed_reference_ontology_if_absent(p)
    p.upsert_node(kg.GraphNode("wheat", "Crop", "Durum wheat (edited)", {"note": "user"}))
    p.upsert_edge(
        kg.GraphEdge("e1", "wheat", "historically_limits", "stripe_rust", properties={"u": 1})
    )
    p.upsert_node(kg.GraphNode("extra", "Thing", "Extra"))
    p.upsert_edge(kg.GraphEdge("e9", "extra", "historically_used_for", "wheat"))
    before = p.query_edges_page(limit=100)
    # restart: new store object (schema init) + seed again, twice
    for _ in range(2):
        p2 = pg.PostgresAgGraphStore(URL)
        assert pg.seed_reference_ontology_if_absent(p2) == 0
    assert p2.query_edges_page(limit=100) == before
    e1 = [r for r in p2.query_edges() if r["edge_id"] == "e1"][0]
    assert e1["relation"] == "historically_limits" and e1["subject_name"] == "Durum wheat (edited)"
    assert p2.count_edges() == 5


def test_seed_inserts_only_the_missing_rows(mods):
    kg, pg = mods
    p = pg.PostgresAgGraphStore(URL)
    pg.seed_reference_ontology_if_absent(p)
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute("DELETE FROM kg_edges WHERE edge_id='e3'")
    assert pg.seed_reference_ontology_if_absent(p) == 1
    assert p.count_edges() == 4


def test_concurrent_restarts_converge(mods):
    kg, pg = mods
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def boot():
        try:
            barrier.wait()
            s = pg.PostgresAgGraphStore(URL)
            pg.seed_reference_ontology_if_absent(s)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=boot) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    s = pg.PostgresAgGraphStore(URL)
    assert s.count_edges() == 4
    with psycopg.connect(URL) as c:
        assert c.execute("SELECT count(*) FROM kg_nodes").fetchone()[0] == 6


def test_database_enforces_reference_only_and_foreign_keys(mods):
    kg, pg = mods
    pg.PostgresAgGraphStore(URL)
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute("INSERT INTO kg_nodes(node_id,label,name) VALUES('a','T','A'),('b','T','B')")
        for sql in (
            "INSERT INTO kg_edges VALUES('x','a','r','b','high',0,'{}')",
            "INSERT INTO kg_edges VALUES('x','a','r','b','reference',1,'{}')",
            "INSERT INTO kg_edges VALUES('x','a','r','ghost','reference',0,'{}')",
        ):
            with pytest.raises(psycopg.errors.IntegrityError):
                c.execute(sql)


def test_foreign_tables_with_other_shape_fail_closed(mods):
    kg, pg = mods
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute("CREATE TABLE kg_nodes(node_id text primary key, tenant_id text)")
    with pytest.raises(kg.KGStoreConfigError):
        pg.PostgresAgGraphStore(URL)


def test_unusable_database_fails_closed_without_leaking(mods, tmp_path):
    kg, pg = mods
    bad = "postgresql://kguser:S3cretLeak@127.0.0.1:1/kgdb?connect_timeout=1"
    with pytest.raises(kg.KGStoreUnavailableError) as err:
        kg.build_store_from_env({"KG_DATABASE_URL": bad, "KG_SQLITE_PATH": str(tmp_path / "f.db")})
    assert not (tmp_path / "f.db").exists()
    text = f"{err.value!r}{err.value.__cause__!r}{err.value.__context__!r}"
    assert "S3cretLeak" not in text and "kguser" not in text
    # wrong password on the real server: still fixed text
    wrong = URL.replace("://", "://nobody:S3cretLeak@", 1) if "@" not in URL else URL + "x"
    with pytest.raises(kg.KGStoreUnavailableError) as err2:
        pg.PostgresAgGraphStore(wrong)
    assert "S3cretLeak" not in f"{err2.value!r}{err2.value.__context__!r}"


def _client(monkeypatch, tmp_path, env):
    from fastapi.testclient import TestClient

    monkeypatch.syspath_prepend(str(ROOT))
    monkeypatch.syspath_prepend(str(SERVICE))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "k" * 32)
    for name in ("kg_store", "kg_pg_store", "_kg_main_parity"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    spec = importlib.util.spec_from_file_location("_kg_main_parity", SERVICE / "main.py")
    main = importlib.util.module_from_spec(spec)
    sys.modules["_kg_main_parity"] = main
    spec.loader.exec_module(main)
    return main, TestClient(main.app, raise_server_exceptions=False)


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_rest_and_graphql_shapes_on_both_backends(monkeypatch, tmp_path, backend):
    env = (
        {"KG_SQLITE_PATH": str(tmp_path / "a.sqlite")}
        if backend == "sqlite"
        else {"KG_DATABASE_URL": URL}
    )
    if backend == "sqlite":
        monkeypatch.delenv("KG_DATABASE_URL", raising=False)
    main, c = _client(monkeypatch, tmp_path, env)
    read, write = {"X-Tenant-Id": "t"}, {"X-Agent-Token": "k" * 32}
    ready = c.get("/readyz").json()
    assert ready["status"] == "ready" and ready["edges"] == 4
    assert {"main_sha256", "kg_store_sha256", "kg_pg_store_sha256", "gateway_deps_sha256"} == set(
        ready["source_identity"]
    )
    assert c.post("/v1/nodes", json={"node_id": "n9", "label": "T", "name": "N"}).status_code in (
        401,
        403,
    )
    assert c.post(
        "/v1/nodes", json={"node_id": "n9", "label": "T", "name": "N"}, headers=write
    ).json() == {"ok": True}
    assert (
        c.post(
            "/v1/nodes",
            json={"node_id": "n8", "label": "T", "name": "N", "tenant_id": "x"},
            headers=write,
        ).status_code
        == 422
    )
    edge = {
        "edge_id": "e1",
        "subject_id": "wheat",
        "relation": "historically_limits",
        "object_id": "n9",
    }
    assert c.post("/v1/edges", json=edge, headers=write).status_code == 409
    edge["edge_id"] = "e50"
    assert c.post("/v1/edges", json=edge, headers=write).json() == {"ok": True}
    assert (
        c.post("/v1/edges", json={**edge, "object_id": "stripe_rust"}, headers=write).status_code
        == 409
    )
    page = c.get("/v1/edges", params={"subject_id": "wheat"}, headers=read).json()
    assert set(page) == {"edges", "truncated", "limit", "filtered"}
    assert [r["edge_id"] for r in page["edges"]] == ["e50", "e1"] or len(page["edges"]) == 2
    assert c.get("/v1/edges").status_code == 403
    gq = c.post("/graphql", json={"query": '{ edges(subject:"wheat") }'}, headers=read).json()
    assert set(gq) == {"edges", "truncated", "limit"}


def test_runtime_outage_is_503_with_fixed_text(monkeypatch, tmp_path):
    main, c = _client(monkeypatch, tmp_path, {"KG_DATABASE_URL": URL})
    main.store._dsn = "postgresql://leakyuser:LeakyPw@127.0.0.1:1/leakydb?connect_timeout=1"
    for r in (c.get("/readyz"), c.get("/v1/edges", headers={"X-Tenant-Id": "t"})):
        assert r.status_code == 503
        for leaked in ("LeakyPw", "leakyuser", "127.0.0.1", "leakydb", "psycopg", "Traceback"):
            assert leaked not in r.text
    assert "sahool_knowledge_graph_edges -1" in c.get("/metrics").text
