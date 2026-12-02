"""PostgreSQL storage for the Knowledge Graph: an explicit opt-in backend.

SQLite (``kg_store.SQLiteAgGraphStore``) stays the default. This backend is selected only
when ``KG_DATABASE_URL`` is set (see ``kg_store.build_store_from_env``) and it points at a
**dedicated, private** database — never the business database. There is no SQLite migration
and no copying of data: the first start creates empty tables and inserts the seed
references if absent.

Contract kept identical to the SQLite store (and proven by parity tests):

* the global-reference-only write guard (``assert_global_reference_record``) runs on every
  write — the same function, not a copy;
* edge reads are bounded and deterministically ordered. Ordering uses ``COLLATE "C"`` so it
  is byte-wise like SQLite's BINARY, whatever collation the server database was created with;
* ``edge_id`` is an identity: re-posting it with other endpoints is refused atomically
  (``EdgeConflictError``) by one ``INSERT .. ON CONFLICT .. WHERE`` statement;
* foreign keys are enforced by the server; an orphan edge is refused (``OrphanEdgeError``)
  and stores nothing;
* ``confidence='reference'`` and ``prescriptive=0`` are table CHECK constraints;
* ``properties_json`` stays TEXT, so REST/GraphQL row shapes are byte-identical.

Operational rules:

* schema creation and seeding run in one transaction behind a transaction-scoped advisory
  lock, so any number of concurrent restarts converge to the same state;
* the seed is insert-if-absent (``ON CONFLICT DO NOTHING``): a user's change to a seeded
  row survives every restart;
* a configured but unusable database fails closed — no fallback to SQLite — and every
  error is a fixed message: the DSN, host, driver text and SQL are never logged or returned.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from kg_store import (
    EdgeConflictError,
    GraphEdge,
    GraphNode,
    KGStoreConfigError,
    KGStoreUnavailableError,
    OrphanEdgeError,
    assert_global_reference_record,
    reference_seed,
    resolve_page_limit,
)

_UNAVAILABLE = "knowledge graph PostgreSQL store unavailable"
_SCHEMA_LOCK_KEY = "sahool.knowledge-graph.schema"
CONNECT_TIMEOUT_SECONDS = 5
_OPTIONS = "-c statement_timeout=10000 -c idle_in_transaction_session_timeout=15000"

_DDL = (
    """CREATE TABLE IF NOT EXISTS kg_nodes (
        node_id TEXT PRIMARY KEY,
        label TEXT NOT NULL,
        name TEXT NOT NULL,
        properties_json TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE IF NOT EXISTS kg_edges (
        edge_id TEXT PRIMARY KEY,
        subject_id TEXT NOT NULL REFERENCES kg_nodes(node_id),
        relation TEXT NOT NULL,
        object_id TEXT NOT NULL REFERENCES kg_nodes(node_id),
        confidence TEXT NOT NULL CHECK(confidence='reference'),
        prescriptive INTEGER NOT NULL CHECK(prescriptive=0),
        properties_json TEXT NOT NULL DEFAULT '{}'
    )""",
    "CREATE INDEX IF NOT EXISTS idx_kg_edges_subject ON kg_edges(subject_id)",
    "CREATE INDEX IF NOT EXISTS idx_kg_edges_relation ON kg_edges(relation)",
)
_EXPECTED_COLUMNS = {
    "kg_nodes": {"node_id", "label", "name", "properties_json"},
    "kg_edges": {
        "edge_id",
        "subject_id",
        "relation",
        "object_id",
        "confidence",
        "prescriptive",
        "properties_json",
    },
}

_NODE_INSERT = "INSERT INTO kg_nodes(node_id,label,name,properties_json) VALUES(%s,%s,%s,%s)"
_EDGE_INSERT = (
    "INSERT INTO kg_edges(edge_id,subject_id,relation,object_id,confidence,prescriptive,"
    "properties_json) VALUES(%s,%s,%s,%s,%s,%s,%s)"
)


def _endpoint(url: str | None) -> tuple[str, int, str] | None:
    if not url or not url.strip():
        return None
    try:
        parts = urlsplit(url.strip())
        return ((parts.hostname or "").lower(), parts.port or 5432, parts.path.lstrip("/"))
    except ValueError:
        return None


def _node_params(node: GraphNode) -> tuple[Any, ...]:
    return (
        node.node_id,
        node.label,
        node.name,
        json.dumps(node.properties or {}, ensure_ascii=False),
    )


def _edge_params(edge: GraphEdge) -> tuple[Any, ...]:
    return (
        edge.edge_id,
        edge.subject_id,
        edge.relation,
        edge.object_id,
        edge.confidence,
        0,
        json.dumps(edge.properties or {}, ensure_ascii=False),
    )


class PostgresAgGraphStore:
    def __init__(self, dsn: str, *, init_schema: bool = True) -> None:
        if not dsn or not dsn.strip():
            raise KGStoreConfigError("KG_DATABASE_URL is empty")
        if not dsn.strip().startswith(("postgres://", "postgresql://")):
            raise KGStoreConfigError("KG_DATABASE_URL must be a postgresql:// URL")
        self._dsn = dsn.strip()
        if init_schema:
            self._init_schema()

    # ── configuration ────────────────────────────────────────────────────────────
    @staticmethod
    def assert_dedicated(kg_url: str, business_url: str | None) -> None:
        """Refuse to run on the business database (same host, port and database name)."""
        kg, business = _endpoint(kg_url), _endpoint(business_url)
        if kg is not None and kg == business:
            raise KGStoreConfigError(
                "KG_DATABASE_URL must be a dedicated database, not the business DATABASE_URL"
            )

    # ── connection ───────────────────────────────────────────────────────────────
    def _connect(self) -> Any:
        # The redacted error is raised OUTSIDE the except block, so the driver exception
        # (host, user, port in its text) is not even kept as ``__context__``.
        try:
            import psycopg
            from psycopg.rows import dict_row

            return psycopg.connect(
                self._dsn,
                connect_timeout=CONNECT_TIMEOUT_SECONDS,
                application_name="sahool-knowledge-graph",
                options=_OPTIONS,
                row_factory=dict_row,
            )
        except Exception:  # noqa: BLE001 - driver text can carry host/user; never echo it
            pass
        raise KGStoreUnavailableError(_UNAVAILABLE)

    def _run(self, work: Callable[[Any], Any]) -> Any:
        """One transaction. Domain errors pass through; anything else is redacted."""
        import psycopg

        conn = self._connect()
        orphan = False
        try:
            with conn:
                return work(conn)
        except (EdgeConflictError, OrphanEdgeError, KGStoreConfigError, ValueError):
            raise
        except psycopg.errors.ForeignKeyViolation:
            orphan = True
        except Exception:  # noqa: BLE001
            pass
        finally:
            conn.close()
        if orphan:
            raise OrphanEdgeError("edge references a node that does not exist")
        raise KGStoreUnavailableError(_UNAVAILABLE)

    # ── schema ───────────────────────────────────────────────────────────────────
    def _init_schema(self) -> None:
        def work(conn: Any) -> None:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (_SCHEMA_LOCK_KEY,))
            for statement in _DDL:
                conn.execute(statement)
            for table, expected in _EXPECTED_COLUMNS.items():
                rows = conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema=current_schema() AND table_name=%s",
                    (table,),
                ).fetchall()
                if {r["column_name"] for r in rows} != expected:
                    raise KGStoreConfigError(
                        "existing kg_* tables do not match the expected schema; "
                        "point KG_DATABASE_URL at a dedicated, empty database"
                    )
            fks = conn.execute(
                "SELECT count(*) AS n FROM pg_constraint "
                "WHERE contype='f' AND conrelid='kg_edges'::regclass"
            ).fetchone()["n"]
            if fks != 2:
                raise KGStoreConfigError(
                    "kg_edges lacks its foreign keys; refusing to run without orphan protection"
                )

        self._run(work)

    # ── writes ───────────────────────────────────────────────────────────────────
    def upsert_node(self, node: GraphNode) -> None:
        assert_global_reference_record(node)
        self._run(
            lambda conn: conn.execute(
                _NODE_INSERT + " ON CONFLICT(node_id) DO UPDATE SET label=EXCLUDED.label,"
                "name=EXCLUDED.name,properties_json=EXCLUDED.properties_json",
                _node_params(node),
            )
        )

    def upsert_edge(self, edge: GraphEdge) -> None:
        assert_global_reference_record(edge)

        def work(conn: Any) -> Any:
            # The WHERE makes the conflict path a no-op when the stored endpoints differ, in
            # the same statement: no row returned means the edge_id belongs to other endpoints.
            return conn.execute(
                _EDGE_INSERT + " ON CONFLICT(edge_id) DO UPDATE SET relation=EXCLUDED.relation,"
                "properties_json=EXCLUDED.properties_json "
                "WHERE kg_edges.subject_id=EXCLUDED.subject_id "
                "AND kg_edges.object_id=EXCLUDED.object_id RETURNING edge_id",
                _edge_params(edge),
            ).fetchone()

        if self._run(work) is None:
            raise EdgeConflictError(
                f"edge_id {edge.edge_id!r} already links different endpoints; "
                "use a new edge_id to connect other nodes"
            )

    def seed_if_absent(self, nodes: list[GraphNode], edges: list[GraphEdge]) -> int:
        """Insert missing seed rows only; never overwrite. Returns the edges inserted."""
        for record in (*nodes, *edges):
            assert_global_reference_record(record)

        def work(conn: Any) -> int:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (_SCHEMA_LOCK_KEY,))
            for node in nodes:
                conn.execute(_NODE_INSERT + " ON CONFLICT(node_id) DO NOTHING", _node_params(node))
            inserted = 0
            for edge in edges:
                cur = conn.execute(
                    _EDGE_INSERT + " ON CONFLICT(edge_id) DO NOTHING", _edge_params(edge)
                )
                inserted += cur.rowcount
            return inserted

        return int(self._run(work))

    # ── reads ────────────────────────────────────────────────────────────────────
    def count_edges(self) -> int:
        row = self._run(lambda conn: conn.execute("SELECT COUNT(*) AS n FROM kg_edges").fetchone())
        return int(row["n"])

    def query_edges_page(
        self,
        *,
        subject_id: str | None = None,
        relation: str | None = None,
        object_id: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        filtered = bool(subject_id or relation or object_id)
        effective = resolve_page_limit(filtered, limit)
        query = (
            "SELECT e.edge_id,e.subject_id,s.name AS subject_name,e.relation,e.object_id,"
            "o.name AS object_name,e.confidence,e.prescriptive,e.properties_json "
            "FROM kg_edges e JOIN kg_nodes s ON s.node_id=e.subject_id "
            "JOIN kg_nodes o ON o.node_id=e.object_id WHERE TRUE"
        )
        params: list[Any] = []
        if subject_id:
            query += " AND e.subject_id=%s"
            params.append(subject_id)
        if relation:
            query += " AND e.relation=%s"
            params.append(relation)
        if object_id:
            query += " AND e.object_id=%s"
            params.append(object_id)
        query += (
            ' ORDER BY e.subject_id COLLATE "C", e.relation COLLATE "C", '
            'e.object_id COLLATE "C", e.edge_id COLLATE "C" LIMIT %s'
        )
        params.append(effective + 1)
        rows = self._run(lambda conn: conn.execute(query, params).fetchall())
        return {
            "edges": rows[:effective],
            "truncated": len(rows) > effective,
            "limit": effective,
            "filtered": filtered,
        }

    def query_edges(
        self,
        *,
        subject_id: str | None = None,
        relation: str | None = None,
        object_id: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        return self.query_edges_page(
            subject_id=subject_id, relation=relation, object_id=object_id, limit=limit
        )["edges"]

    def graph_context_for_crop(self, crop_id: str) -> dict[str, Any]:
        return {
            "type": "kg_annotation",
            "verified": False,
            "decision_authority": "none",
            "edges": self.query_edges(subject_id=crop_id),
        }


def seed_reference_ontology_if_absent(store: PostgresAgGraphStore) -> int:
    nodes, edges = reference_seed()
    return store.seed_if_absent(nodes, edges)
