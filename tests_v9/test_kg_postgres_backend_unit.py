"""Knowledge Graph PostgreSQL backend: selection, fail-closed, redaction, shipping (no server).

SQLite stays the default; PostgreSQL is an explicit opt-in (``KG_STORE_BACKEND=postgres`` with
``KG_DATABASE_URL``). These tests
need neither a server nor the psycopg driver. The real-server parity tests are in
``test_kg_postgres_parity.py``.
"""

from __future__ import annotations

import hashlib
import importlib
import re
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "services" / "knowledge-graph"
# A decoy credential that must never reach any error text. It is assembled at runtime so secret
# scanners do not read a test literal as a leaked password (gitleaks generic-api-key on #1728).
DSN_CANARY = "-".join(("canary", "kg", "dsn", "redaction", "7f3a"))


@pytest.fixture
def kg(monkeypatch):
    monkeypatch.syspath_prepend(str(SERVICE))
    for name in ("kg_store", "kg_pg_store"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    return importlib.import_module("kg_store")


@pytest.mark.parametrize("backend", [None, "", "sqlite", "SQLite "])
def test_sqlite_is_the_default_when_kg_store_backend_is_unset(kg, tmp_path, backend):
    env = {"KG_SQLITE_PATH": str(tmp_path / "kg.sqlite")}
    if backend is not None:
        env["KG_STORE_BACKEND"] = backend
    store = kg.build_store_from_env(env)
    assert isinstance(store, kg.SQLiteAgGraphStore)
    assert "kg_pg_store" not in sys.modules


def test_default_is_sqlite_and_env_is_not_mutated(kg, tmp_path):
    env = {"KG_SQLITE_PATH": str(tmp_path / "kg.sqlite")}
    before = dict(env)
    store = kg.build_store_from_env(env)
    assert isinstance(store, kg.SQLiteAgGraphStore)
    assert store.count_edges() == 4
    assert env == before, "the selector reads the mapping; it must never write to it"
    assert "kg_pg_store" not in sys.modules, "SQLite default must not import the PG backend"


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_database_url_keeps_sqlite(kg, tmp_path, blank):
    env = {"KG_SQLITE_PATH": str(tmp_path / "kg.sqlite"), "KG_DATABASE_URL": blank}
    assert isinstance(kg.build_store_from_env(env), kg.SQLiteAgGraphStore)


@pytest.mark.parametrize(
    "env",
    [
        {"KG_STORE_BACKEND": "postgres"},
        {"KG_STORE_BACKEND": "mysql"},
        {"KG_STORE_BACKEND": "sqlite", "KG_DATABASE_URL": f"postgresql://u:{DSN_CANARY}@h/db"},
        {"KG_STORE_BACKEND": "postgres", "KG_DATABASE_URL": f"mysql://u:{DSN_CANARY}@h/db"},
        # A URL alone is not an opt-in: KG_STORE_BACKEND unset keeps SQLite the default, and
        # a stray KG_DATABASE_URL is refused rather than silently ignored.
        {"KG_DATABASE_URL": f"postgresql://u:{DSN_CANARY}@h/db"},
    ],
)
def test_misconfiguration_fails_closed_without_the_dsn(kg, env, tmp_path):
    env = {**env, "KG_SQLITE_PATH": str(tmp_path / "must-not-be-created.sqlite")}
    with pytest.raises(kg.KGStoreConfigError) as err:
        kg.build_store_from_env(env)
    assert DSN_CANARY not in str(err.value) and DSN_CANARY not in repr(err.value)
    assert not (tmp_path / "must-not-be-created.sqlite").exists(), "no silent SQLite fallback"


@pytest.mark.parametrize(
    ("kg_url", "business_url"),
    [
        ("postgresql://u@db.internal:5432/%73ahool", "postgresql://o@db.internal:5432/sahool"),
        ("postgresql://u@db.internal:5432?dbname=sahool", "postgresql://o@db.internal/sahool"),
        ("postgresql://u@localhost:5432/sahool", "postgresql://o@127.0.0.1/sahool"),
        ("postgresql://u@[::1]/sahool", "postgresql://o@localhost:5432/sahool"),
    ],
    ids=["percent-encoded-dbname", "dbname-query", "localhost-vs-127", "ipv6-loopback"],
)
def test_equivalent_spellings_of_the_business_database_are_refused(kg, kg_url, business_url):
    """Copilot/Devin/hospital F3 on #1728: libpq resolves these to the same database."""
    pytest.importorskip("psycopg")
    sys.modules.pop("kg_pg_store", None)
    pg = importlib.import_module("kg_pg_store")
    with pytest.raises(kg.KGStoreConfigError):
        pg.PostgresAgGraphStore.assert_dedicated(kg_url, business_url)


def test_business_database_is_refused(kg, tmp_path):
    url = f"postgresql://u:{DSN_CANARY}@db.internal:5432/sahool"
    env = {
        "KG_STORE_BACKEND": "postgres",
        "KG_DATABASE_URL": url,
        "DATABASE_URL": "postgres://other:pw@DB.internal/sahool",
        "KG_SQLITE_PATH": str(tmp_path / "x.sqlite"),
    }
    with pytest.raises(kg.KGStoreConfigError) as err:
        kg.build_store_from_env(env)
    assert DSN_CANARY not in str(err.value)


def test_unreachable_database_fails_closed_and_redacts(kg, tmp_path):
    pytest.importorskip("psycopg")
    env = {
        "KG_STORE_BACKEND": "postgres",
        "KG_DATABASE_URL": f"postgresql://kguser:{DSN_CANARY}@127.0.0.1:1/kgdb?connect_timeout=1",
        "KG_SQLITE_PATH": str(tmp_path / "x.sqlite"),
    }
    with pytest.raises(kg.KGStoreUnavailableError) as err:
        kg.build_store_from_env(env)
    text = (
        str(err.value) + repr(err.value) + repr(err.value.__cause__) + repr(err.value.__context__)
    )
    for leaked in (DSN_CANARY, "kguser", "127.0.0.1", "kgdb"):
        assert leaked not in text
    assert not (tmp_path / "x.sqlite").exists()


def test_source_identity_covers_the_pg_module_everywhere():
    main = (SERVICE / "main.py").read_text(encoding="utf-8")
    assert '"kg_pg_store_sha256"' in main
    for rel in (
        "scripts/staging/kg_runtime_parity_collector.py",
        "scripts/architecture/s4_kg_runtime_parity_receipt_guard.py",
    ):
        assert '"kg_pg_store_sha256"' in (ROOT / rel).read_text(encoding="utf-8"), rel


def test_image_ships_the_module_pinned_driver_and_stays_non_root():
    docker = (SERVICE / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY services/knowledge-graph/kg_pg_store.py /app/kg_pg_store.py" in docker
    assert re.search(r"^USER sahool$", docker, re.M), "the image must not run as root"
    assert not re.search(r"^\s*VOLUME\b", docker, re.M | re.I)
    reqs = (SERVICE / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert any(re.fullmatch(r"psycopg\[binary\]==\d+\.\d+\.\d+", line.strip()) for line in reqs)


def test_main_keeps_auth_and_routes_unchanged():
    main = (SERVICE / "main.py").read_text(encoding="utf-8")
    routes = re.findall(r'@app\.(get|post)\("([^"]+)"', main)
    assert routes == [
        ("get", "/healthz"),
        ("get", "/metrics"),
        ("get", "/readyz"),
        ("post", "/v1/nodes"),
        ("post", "/v1/edges"),
        ("get", "/v1/edges"),
        ("post", "/graphql"),
    ]
    assert main.count("Depends(require_service_token)") == 2
    # F180-N06 (ADR-0053): the reads prove their tenant (signed assertion or user token).
    assert main.count("Depends(require_kg_tenant)") == 2
    assert "require_trusted_tenant" not in main, "it trusts an unsigned X-Tenant-Id header"


def test_pg_module_never_logs_or_formats_the_dsn():
    src = (SERVICE / "kg_pg_store.py").read_text(encoding="utf-8")
    assert "print(" not in src and "logging" not in src
    assert not re.search(r"f[\"'][^\"']*\{[^}]*dsn", src), "no f-string may embed the DSN"
