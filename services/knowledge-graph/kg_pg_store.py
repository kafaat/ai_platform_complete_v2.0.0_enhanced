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

# Ordinary or partitioned tables in user schemas, other than ours and those an extension owns.
_FOREIGN_TABLES_SQL = """
SELECT count(*) AS n FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind IN ('r', 'p')
   AND n.nspname NOT IN ('pg_catalog', 'information_schema')
   AND n.nspname NOT LIKE 'pg\\_toast%'
   AND c.relname NOT IN ('kg_nodes', 'kg_edges')
   AND NOT EXISTS (SELECT 1 FROM pg_depend d
                    WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')
"""
_EDGE_FK_SQL = """
SELECT a.attname AS col, con.convalidated AS valid,
       con.confdeltype AS on_delete, con.confupdtype AS on_update
  FROM pg_constraint con
  JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = con.conkey[1]
  JOIN pg_attribute ra ON ra.attrelid = con.confrelid AND ra.attnum = con.confkey[1]
 WHERE con.contype = 'f' AND con.conrelid = 'kg_edges'::regclass
   AND con.confrelid = 'kg_nodes'::regclass AND cardinality(con.conkey) = 1
   AND ra.attname = 'node_id'
"""
_EDGE_CHECK_SQL = """
SELECT pg_get_constraintdef(oid) AS def, convalidated AS valid
  FROM pg_constraint WHERE contype = 'c' AND conrelid = 'kg_edges'::regclass
"""

_NODE_INSERT = "INSERT INTO kg_nodes(node_id,label,name,properties_json) VALUES(%s,%s,%s,%s)"
_EDGE_INSERT = (
    "INSERT INTO kg_edges(edge_id,subject_id,relation,object_id,confidence,prescriptive,"
    "properties_json) VALUES(%s,%s,%s,%s,%s,%s,%s)"
)


_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})


def _endpoint(url: str | None) -> tuple[str, int, str] | None:
    """The database libpq would actually reach: (host, port, dbname), as libpq parses the DSN.

    Percent-decoding, ``?dbname=``/``?host=``/``?port=`` query overrides and libpq's defaults
    (dbname = user) are applied by the driver's own parser, so equivalent spellings of one
    database compare equal. Loopback aliases collapse to one host. A DSN the parser rejects is
    an error, never proof that two databases differ.
    """
    if not url or not url.strip():
        return None
    try:
        from psycopg.conninfo import conninfo_to_dict

        params = conninfo_to_dict(url.strip())
    except Exception:  # noqa: BLE001 - parser text can carry the DSN; never echo it
        params = None
    if params is None:
        raise KGStoreConfigError("a database URL could not be parsed")
    host = str(params.get("host") or "localhost").split(",")[0].strip().lower()
    if host in _LOOPBACK or host.startswith("/"):
        host = "localhost"
    try:
        port = int(str(params.get("port") or "5432").split(",")[0])
    except ValueError:
        raise KGStoreConfigError("a database URL has an invalid port") from None
    dbname = str(params.get("dbname") or params.get("user") or "")
    return host, port, dbname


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
        bad_input = False
        try:
            with conn:
                return work(conn)
        except (EdgeConflictError, OrphanEdgeError, KGStoreConfigError, ValueError):
            raise
        except psycopg.errors.ForeignKeyViolation:
            orphan = True
        except psycopg.DataError:
            bad_input = True
        except Exception:  # noqa: BLE001
            pass
        finally:
            conn.close()
        if orphan:
            raise OrphanEdgeError("edge references a node that does not exist")
        if bad_input:
            raise ValueError("a value is not storable in the knowledge graph")
        raise KGStoreUnavailableError(_UNAVAILABLE)

    # ── schema ───────────────────────────────────────────────────────────────────
    def _init_schema(self) -> None:
        def work(conn: Any) -> None:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (_SCHEMA_LOCK_KEY,))
            # Server-side dedication: whatever the URL spelling or host alias, a database that
            # already holds tables other than kg_* (outside extension-owned ones) is not ours.
            # This catches the business database even when the URL comparison cannot.
            foreign = conn.execute(_FOREIGN_TABLES_SQL).fetchone()["n"]
            if foreign:
                raise KGStoreConfigError(
                    "the database holds tables that are not the knowledge graph's; "
                    "point KG_DATABASE_URL at a dedicated, empty database"
                )
            for statement in _DDL:
                conn.execute(statement)
            for table, expected in _EXPECTED_COLUMNS.items():
                rows = conn.execute(
                    "SELECT column_name, is_nullable FROM information_schema.columns "
                    "WHERE table_schema=current_schema() AND table_name=%s",
                    (table,),
                ).fetchall()
                # Every column is NOT NULL in the DDL; a dropped NOT NULL is a different schema.
                if {r["column_name"] for r in rows} != expected or any(
                    r["is_nullable"] != "NO" for r in rows
                ):
                    raise KGStoreConfigError(
                        "existing kg_* tables do not match the expected schema; "
                        "point KG_DATABASE_URL at a dedicated, empty database"
                    )
            # Both endpoints, each referencing kg_nodes(node_id), validated: a table whose two
            # foreign keys sit on one column would pass a mere count and accept orphan objects.
            # Only NO ACTION ('a') or RESTRICT ('r'): CASCADE or SET NULL/DEFAULT on a node
            # delete would erase or rewrite edges instead of refusing the delete.
            fk_columns = {
                r["col"]
                for r in conn.execute(_EDGE_FK_SQL).fetchall()
                if r["valid"] and r["on_delete"] in ("a", "r") and r["on_update"] in ("a", "r")
            }
            if fk_columns != {"subject_id", "object_id"}:
                raise KGStoreConfigError(
                    "kg_edges lacks validated foreign keys on both endpoints; "
                    "refusing to run without orphan protection"
                )
            # Each predicate in its own validated CHECK, matched exactly: a single combined
            # ``confidence='reference' OR prescriptive=0`` would pass a substring match.
            checks = {
                r["def"].replace(" ", "").replace("::text", "").lower()
                for r in conn.execute(_EDGE_CHECK_SQL).fetchall()
                if r["valid"]
            }
            if not {"check((confidence='reference'))", "check((prescriptive=0))"} <= checks:
                raise KGStoreConfigError(
                    "kg_edges lacks its reference-only CHECK constraints; "
                    "point KG_DATABASE_URL at a dedicated, empty database"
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
