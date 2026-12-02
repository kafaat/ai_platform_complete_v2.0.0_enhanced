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

try:
    import psycopg
except ImportError:  # pragma: no cover - the gate below reports it
    psycopg = None

# No module-level skip: every test here is `integration`, so `-m unit` deselects them without
# importing a driver or recording a skip (unit_skip_inventory_guard counts a module-level skip
# as an undeclared one). Where they are selected, the gate decides.
if not URL and os.getenv("KG_POSTGRES_CERTIFICATION_REQUIRED") == "1":  # pragma: no cover
    # The CI job that provides the database sets this: absence there is a failure, never a
    # green skip — and it fails at collection, before any test could read as passed.
    pytest.fail(
        "KG_POSTGRES_CERTIFICATION_REQUIRED=1 but KG_TEST_POSTGRES_URL is not set", pytrace=False
    )


@pytest.fixture(scope="session", autouse=True)
def live_pg_required():
    if not URL:  # pragma: no cover
        pytest.skip("KG_TEST_POSTGRES_URL not set (real PostgreSQL required)")
    if psycopg is None:  # pragma: no cover
        if os.getenv("KG_POSTGRES_CERTIFICATION_REQUIRED") == "1":
            pytest.fail(
                "KG_POSTGRES_CERTIFICATION_REQUIRED=1 but psycopg is not installed", pytrace=False
            )
        pytest.skip("psycopg not installed")


@pytest.fixture
def mods(monkeypatch):
    monkeypatch.syspath_prepend(str(SERVICE))
    for name in ("kg_store", "kg_pg_store"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    return importlib.import_module("kg_store"), importlib.import_module("kg_pg_store")


@pytest.fixture(autouse=True)
def clean_db(live_pg_required):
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
    # The same domain refusal on both backends (SQLite used to leak sqlite3.IntegrityError).
    with pytest.raises(kg.OrphanEdgeError):
        store.upsert_edge(kg.GraphEdge("e1", "a", "historically_limits", "ghost"))
    with pytest.raises(kg.OrphanEdgeError):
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
        kg.build_store_from_env(
            {
                "KG_STORE_BACKEND": "postgres",
                "KG_DATABASE_URL": bad,
                "KG_SQLITE_PATH": str(tmp_path / "f.db"),
            }
        )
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
        else {"KG_STORE_BACKEND": "postgres", "KG_DATABASE_URL": URL}
    )
    if backend == "sqlite":
        monkeypatch.delenv("KG_DATABASE_URL", raising=False)
        monkeypatch.delenv("KG_STORE_BACKEND", raising=False)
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
    # The exact bytewise order (subject, relation, object, edge_id), not merely the length:
    # both rows share subject "wheat", so the relation decides.
    seed_relation = sys.modules["kg_store"].SEED_REFERENCE_RELATIONS[0]
    rows = {"e50": ("historically_limits", "n9"), "e1": (seed_relation, "stripe_rust")}
    expected = sorted(rows, key=lambda e: (rows[e][0].encode(), rows[e][1].encode(), e.encode()))
    assert [r["edge_id"] for r in page["edges"]] == expected
    assert c.get("/v1/edges").status_code == 403
    gq = c.post("/graphql", json={"query": '{ edges(subject:"wheat") }'}, headers=read).json()
    assert set(gq) == {"edges", "truncated", "limit"}


def test_runtime_outage_is_503_with_fixed_text(monkeypatch, tmp_path):
    main, c = _client(
        monkeypatch, tmp_path, {"KG_STORE_BACKEND": "postgres", "KG_DATABASE_URL": URL}
    )
    main.store._dsn = "postgresql://leakyuser:LeakyPw@127.0.0.1:1/leakydb?connect_timeout=1"
    for r in (c.get("/readyz"), c.get("/v1/edges", headers={"X-Tenant-Id": "t"})):
        assert r.status_code == 503
        for leaked in ("LeakyPw", "leakyuser", "127.0.0.1", "leakydb", "psycopg", "Traceback"):
            assert leaked not in r.text
    assert "sahool_knowledge_graph_edges -1" in c.get("/metrics").text


# ── Owner acceptance criteria (2026-12-02): persistence, concurrent writes, orphan refusal ──

_PROBE = r"""
import json, os, sys
sys.path.insert(0, os.environ["KG_SERVICE_DIR"])
import kg_store
store = kg_store.build_store_from_env(os.environ)
if sys.argv[1] == "write":
    store.upsert_node(kg_store.GraphNode("persist_node", "Thing", "Persisted", {"v": 1}))
    store.upsert_edge(kg_store.GraphEdge("persist_edge", "wheat", "historically_limits", "persist_node"))
    # A user's change to a seeded row: a later boot must not overwrite it.
    store.upsert_edge(
        kg_store.GraphEdge("e1", "wheat", kg_store.SEED_REFERENCE_RELATIONS[0], "stripe_rust",
                           properties={"edited_by": "user"})
    )
page = store.query_edges_page(limit=100)
print(json.dumps({"count": store.count_edges(), "edges": page["edges"]}, sort_keys=True, default=str))
"""


def _boot(env: dict[str, str], step: str) -> dict:
    """One fresh interpreter = one service start (a restart or a redeploy of the same image)."""
    import json
    import subprocess

    out = subprocess.run(
        [sys.executable, "-c", _PROBE, step],
        env={**os.environ, **env, "KG_SERVICE_DIR": str(SERVICE)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


def _terminate_other_sessions() -> int:
    """Drop every other server session on the test database: what a server restart does to
    the service's connections (each store call opens its own, so nothing may be cached)."""
    with psycopg.connect(URL, autocommit=True) as c:
        return c.execute(
            "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid()"
        ).fetchone()[0]


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_data_survives_restart_and_redeploy(tmp_path, backend):
    env = (
        {"KG_STORE_BACKEND": "postgres", "KG_DATABASE_URL": URL}
        if backend == "postgres"
        else {"KG_SQLITE_PATH": str(tmp_path / "kg.sqlite")}
    )
    if backend == "sqlite":
        env.update({"KG_STORE_BACKEND": "", "KG_DATABASE_URL": ""})
    written = _boot(env, "write")
    assert written["count"] == 5
    if backend == "postgres":
        _terminate_other_sessions()
    restarted = _boot(env, "read")
    redeployed = _boot(env, "read")
    for after in (restarted, redeployed):
        assert after == written, "a restart or a redeploy changed what the graph holds"
    e1 = next(e for e in redeployed["edges"] if e["edge_id"] == "e1")
    assert '"edited_by": "user"' in e1["properties_json"], "the boot seed overwrote a user edit"


def test_concurrent_writes_lose_nothing_and_duplicate_nothing(mods):
    kg, pg = mods
    base = pg.PostgresAgGraphStore(URL)
    pg.seed_reference_ontology_if_absent(base)
    workers, per_worker = 8, 15
    barrier = threading.Barrier(workers)
    errors: list[BaseException] = []
    conflicts: list[int] = []
    _nodes(kg, base, ["race_a", "race_b"])

    def write(worker: int) -> None:
        store = pg.PostgresAgGraphStore(URL, init_schema=False)
        try:
            barrier.wait()
            for i in range(per_worker):
                node = f"w{worker}_n{i}"
                store.upsert_node(kg.GraphNode(node, "Thing", node))
                store.upsert_edge(
                    kg.GraphEdge(f"w{worker}_e{i}", "wheat", "historically_limits", node)
                )
                # Every worker re-posts the same identity with the same endpoints: idempotent.
                store.upsert_edge(
                    kg.GraphEdge("race_same", "race_a", "historically_limits", "race_b")
                )
            # Every worker claims one edge_id with its own endpoint: exactly one may win.
            mine = f"claim_{worker}"
            store.upsert_node(kg.GraphNode(mine, "Thing", mine))
            try:
                store.upsert_edge(kg.GraphEdge("race_claim", "race_a", "historically_limits", mine))
            except kg.EdgeConflictError:
                conflicts.append(worker)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(w,)) for w in range(workers)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    assert len(conflicts) == workers - 1, "two writers both took one edge identity"
    with psycopg.connect(URL) as c:
        edges = c.execute("SELECT count(*), count(DISTINCT edge_id) FROM kg_edges").fetchone()
        nodes = c.execute("SELECT count(*), count(DISTINCT node_id) FROM kg_nodes").fetchone()
        winner = c.execute("SELECT object_id FROM kg_edges WHERE edge_id='race_claim'").fetchone()
    expected_edges = 4 + workers * per_worker + 2  # seed + own edges + race_same + race_claim
    expected_nodes = 6 + 2 + workers * per_worker + workers
    assert edges == (expected_edges, expected_edges), "an edge was lost or duplicated"
    assert nodes == (expected_nodes, expected_nodes), "a node was lost or duplicated"
    assert winner[0] == f"claim_{sorted(set(range(workers)) - set(conflicts))[0]}"


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_orphan_edge_is_a_422_at_the_api_and_stores_nothing(monkeypatch, tmp_path, backend):
    env = (
        {"KG_SQLITE_PATH": str(tmp_path / "o.sqlite")}
        if backend == "sqlite"
        else {"KG_STORE_BACKEND": "postgres", "KG_DATABASE_URL": URL}
    )
    if backend == "sqlite":
        monkeypatch.delenv("KG_DATABASE_URL", raising=False)
        monkeypatch.delenv("KG_STORE_BACKEND", raising=False)
    main, c = _client(monkeypatch, tmp_path, env)
    write = {"X-Agent-Token": "k" * 32}
    before = c.get("/readyz").json()["edges"]
    for edge in (
        {
            "edge_id": "o1",
            "subject_id": "wheat",
            "relation": "historically_limits",
            "object_id": "ghost",
        },
        {
            "edge_id": "o2",
            "subject_id": "ghost",
            "relation": "historically_limits",
            "object_id": "wheat",
        },
    ):
        r = c.post("/v1/edges", json=edge, headers=write)
        assert r.status_code == 422, r.text
        assert r.json() == {"detail": "edge_references_missing_node"}
    assert c.get("/readyz").json()["edges"] == before


# ── Review of #1728 (hospital independent review, Copilot, Devin) ──────────────────────────


def _psql(sql: str) -> None:
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute(sql)


def test_a_database_holding_other_tables_is_refused_whatever_the_url(mods):
    """Server-side dedication: the business database is refused even when its URL is spelled
    so that the URL comparison cannot tell (percent-encoding, ?dbname=, a host alias)."""
    kg, pg = mods
    _psql("CREATE TABLE IF NOT EXISTS fields (id int)")
    try:
        with pytest.raises(kg.KGStoreConfigError, match="not the knowledge graph"):
            pg.PostgresAgGraphStore(URL)
    finally:
        _psql("DROP TABLE IF EXISTS fields")
    assert pg.PostgresAgGraphStore(URL).count_edges() == 0


@pytest.mark.parametrize(
    "edges_ddl",
    [
        # two foreign keys, both on subject_id: a count of 2 passed, object_id unprotected
        """CREATE TABLE kg_edges (edge_id TEXT PRIMARY KEY,
             subject_id TEXT NOT NULL REFERENCES kg_nodes(node_id),
             relation TEXT NOT NULL,
             object_id TEXT NOT NULL,
             confidence TEXT NOT NULL CHECK(confidence='reference'),
             prescriptive INTEGER NOT NULL CHECK(prescriptive=0),
             properties_json TEXT NOT NULL DEFAULT '{}',
             CONSTRAINT second_fk FOREIGN KEY (subject_id) REFERENCES kg_nodes(node_id))""",
        # both foreign keys present but the reference-only CHECKs missing
        """CREATE TABLE kg_edges (edge_id TEXT PRIMARY KEY,
             subject_id TEXT NOT NULL REFERENCES kg_nodes(node_id),
             relation TEXT NOT NULL,
             object_id TEXT NOT NULL REFERENCES kg_nodes(node_id),
             confidence TEXT NOT NULL,
             prescriptive INTEGER NOT NULL,
             properties_json TEXT NOT NULL DEFAULT '{}')""",
        # foreign keys present but NOT VALID: existing orphans would pass unseen
        """CREATE TABLE kg_edges (edge_id TEXT PRIMARY KEY,
             subject_id TEXT NOT NULL, relation TEXT NOT NULL, object_id TEXT NOT NULL,
             confidence TEXT NOT NULL CHECK(confidence='reference'),
             prescriptive INTEGER NOT NULL CHECK(prescriptive=0),
             properties_json TEXT NOT NULL DEFAULT '{}');
           ALTER TABLE kg_edges ADD FOREIGN KEY (subject_id) REFERENCES kg_nodes(node_id)
             NOT VALID;
           ALTER TABLE kg_edges ADD FOREIGN KEY (object_id) REFERENCES kg_nodes(node_id)
             NOT VALID""",
        # one combined CHECK instead of two: a substring match accepted it
        """CREATE TABLE kg_edges (edge_id TEXT PRIMARY KEY,
             subject_id TEXT NOT NULL REFERENCES kg_nodes(node_id),
             relation TEXT NOT NULL,
             object_id TEXT NOT NULL REFERENCES kg_nodes(node_id),
             confidence TEXT NOT NULL, prescriptive INTEGER NOT NULL,
             properties_json TEXT NOT NULL DEFAULT '{}',
             CHECK (confidence='reference' OR prescriptive=0))""",
        # a node delete would cascade into the edges instead of being refused
        """CREATE TABLE kg_edges (edge_id TEXT PRIMARY KEY,
             subject_id TEXT NOT NULL REFERENCES kg_nodes(node_id) ON DELETE CASCADE,
             relation TEXT NOT NULL,
             object_id TEXT NOT NULL REFERENCES kg_nodes(node_id) ON DELETE CASCADE,
             confidence TEXT NOT NULL CHECK(confidence='reference'),
             prescriptive INTEGER NOT NULL CHECK(prescriptive=0),
             properties_json TEXT NOT NULL DEFAULT '{}')""",
        # confidence nullable: a NULL passes CHECK(confidence='reference')
        """CREATE TABLE kg_edges (edge_id TEXT PRIMARY KEY,
             subject_id TEXT NOT NULL REFERENCES kg_nodes(node_id),
             relation TEXT NOT NULL,
             object_id TEXT NOT NULL REFERENCES kg_nodes(node_id),
             confidence TEXT CHECK(confidence='reference'),
             prescriptive INTEGER NOT NULL CHECK(prescriptive=0),
             properties_json TEXT NOT NULL DEFAULT '{}')""",
    ],
    ids=[
        "fks-on-one-column",
        "no-reference-checks",
        "fks-not-valid",
        "combined-check",
        "fk-on-delete-cascade",
        "confidence-nullable",
    ],
)
def test_existing_tables_without_the_full_protections_fail_closed(mods, edges_ddl):
    kg, pg = mods
    _psql(
        "CREATE TABLE kg_nodes (node_id TEXT PRIMARY KEY, label TEXT NOT NULL, "
        "name TEXT NOT NULL, properties_json TEXT NOT NULL DEFAULT '{}')"
    )
    _psql(edges_ddl)
    with pytest.raises(kg.KGStoreConfigError):
        pg.PostgresAgGraphStore(URL)


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_a_nul_character_is_a_422_on_both_backends_not_an_outage(monkeypatch, tmp_path, backend):
    env = (
        {"KG_SQLITE_PATH": str(tmp_path / "nul.sqlite")}
        if backend == "sqlite"
        else {"KG_STORE_BACKEND": "postgres", "KG_DATABASE_URL": URL}
    )
    if backend == "sqlite":
        monkeypatch.delenv("KG_DATABASE_URL", raising=False)
        monkeypatch.delenv("KG_STORE_BACKEND", raising=False)
    main, c = _client(monkeypatch, tmp_path, env)
    r = c.post(
        "/v1/nodes",
        json={"node_id": "nul", "label": "T", "name": "bad\u0000name"},
        headers={"X-Agent-Token": "k" * 32},
    )
    assert r.status_code == 422, r.text
    assert "knowledge_graph_store_unavailable" not in r.text


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("field", ["subject_id", "relation", "object_id"])
def test_a_nul_in_a_read_filter_is_a_422_on_both_backends(monkeypatch, tmp_path, backend, field):
    """Devin on #1729: PostgreSQL answered 500 where SQLite answered an empty page."""
    env = (
        {"KG_SQLITE_PATH": str(tmp_path / "nulf.sqlite")}
        if backend == "sqlite"
        else {"KG_STORE_BACKEND": "postgres", "KG_DATABASE_URL": URL}
    )
    if backend == "sqlite":
        monkeypatch.delenv("KG_DATABASE_URL", raising=False)
        monkeypatch.delenv("KG_STORE_BACKEND", raising=False)
    _, c = _client(monkeypatch, tmp_path, env)
    r = c.get("/v1/edges", params={field: "wh\x00eat"}, headers={"X-Tenant-Id": "t"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == "filter contains a NUL character"


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("field", ["subject", "relation"])
def test_a_nul_in_a_graphql_filter_is_the_same_400_on_both_backends(
    monkeypatch, tmp_path, backend, field
):
    """Hospital review of cb458711: GraphQL gave 400 "not storable" on PG and 200 on SQLite."""
    env = (
        {"KG_SQLITE_PATH": str(tmp_path / "nulg.sqlite")}
        if backend == "sqlite"
        else {"KG_STORE_BACKEND": "postgres", "KG_DATABASE_URL": URL}
    )
    if backend == "sqlite":
        monkeypatch.delenv("KG_DATABASE_URL", raising=False)
        monkeypatch.delenv("KG_STORE_BACKEND", raising=False)
    _, c = _client(monkeypatch, tmp_path, env)
    query = f'{{ edges({field}:"wh\x00eat") }}'
    r = c.post("/graphql", json={"query": query}, headers={"X-Tenant-Id": "t"})
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == "filter contains a NUL character"


def test_the_seed_runs_the_global_reference_guard(mods):
    kg, pg = mods
    store = pg.PostgresAgGraphStore(URL)
    scoped = kg.GraphNode("tenant:abc:field", "Field", "Scoped")
    with pytest.raises(kg.GraphWriteRefused):
        store.seed_if_absent([scoped], [])
    assert store.count_edges() == 0


def test_a_failing_statement_is_redacted_not_raised_raw(mods):
    kg, pg = mods
    store = pg.PostgresAgGraphStore(URL)
    _psql("DROP TABLE kg_edges")
    with pytest.raises(kg.KGStoreUnavailableError) as err:
        store.count_edges()
    text = f"{err.value!r}{err.value.__context__!r}{err.value.__cause__!r}"
    assert "kg_edges" not in text and "UndefinedTable" not in text and "psycopg" not in text


def test_every_store_call_closes_its_connection_and_sets_timeouts(mods):
    kg, pg = mods
    store = pg.PostgresAgGraphStore(URL)
    for _ in range(25):
        store.count_edges()
        store.query_edges_page(limit=5)
    with psycopg.connect(URL) as c:
        left = c.execute(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE application_name = 'sahool-knowledge-graph' AND pid <> pg_backend_pid()"
        ).fetchone()[0]
    assert left == 0, "a store call left its connection open"
    conn = store._connect()
    try:
        assert conn.execute("SHOW statement_timeout").fetchone()["statement_timeout"] == "10s"
        assert (
            conn.execute("SHOW idle_in_transaction_session_timeout").fetchone()[
                "idle_in_transaction_session_timeout"
            ]
            == "15s"
        )
    finally:
        conn.close()


def test_store_routes_never_run_on_the_event_loop(monkeypatch, tmp_path):
    """Devin/Copilot on #1728: a sync driver call inside ``async def`` blocks every request."""
    import inspect

    main, _ = _client(
        monkeypatch, tmp_path, {"KG_STORE_BACKEND": "postgres", "KG_DATABASE_URL": URL}
    )
    for name in ("healthz", "metrics", "readyz", "upsert_node", "upsert_edge", "edges", "graphql"):
        assert not inspect.iscoroutinefunction(getattr(main, name)), name


def test_a_write_waiting_on_a_row_lock_does_not_hold_up_readiness(monkeypatch, tmp_path):
    """Devin on #1729: one slow database operation must not stall an independent request.

    A second connection holds the row lock on seed edge ``e1``; a write to ``e1`` then waits
    inside PostgreSQL. ``/readyz`` sent meanwhile must answer at once. With store calls inside
    ``async def`` the waiting write held the event loop, so readiness (and the lock release
    below) could not run until the statement timeout fired.
    """
    import asyncio
    import time

    import httpx

    main, _ = _client(
        monkeypatch, tmp_path, {"KG_STORE_BACKEND": "postgres", "KG_DATABASE_URL": URL}
    )
    seed_relation = sys.modules["kg_store"].SEED_REFERENCE_RELATIONS[0]
    edge = {
        "edge_id": "e1",
        "subject_id": "wheat",
        "relation": seed_relation,
        "object_id": "stripe_rust",
        "properties": {"edited": True},
    }
    holder = psycopg.connect(URL)
    holder.execute("SELECT 1 FROM kg_edges WHERE edge_id = 'e1' FOR UPDATE")

    async def scenario():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://kg") as client:
            write = asyncio.create_task(
                client.post("/v1/edges", json=edge, headers={"X-Agent-Token": "k" * 32})
            )
            await asyncio.sleep(0.5)
            # Done already means the loop was held: the write ran to its statement timeout
            # before this coroutine could resume.
            assert not write.done(), "the waiting write held the event loop"
            started = time.monotonic()
            ready = await asyncio.wait_for(client.get("/readyz"), timeout=5)
            ready_seconds = time.monotonic() - started
            holder.commit()
            written = await asyncio.wait_for(write, timeout=5)
            return ready, ready_seconds, written

    try:
        ready, ready_seconds, written = asyncio.run(scenario())
    finally:
        holder.close()
    assert ready.status_code == 200, ready.text
    assert ready_seconds < 2, f"/readyz waited {ready_seconds:.1f}s behind a blocked write"
    assert written.status_code == 200, written.text
