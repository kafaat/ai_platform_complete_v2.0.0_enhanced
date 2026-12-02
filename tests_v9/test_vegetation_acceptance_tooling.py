"""Offline contract tests for the manual Vegetation acceptance job (no live service/DB)."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import py_compile
import re
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
RECOVERY = ROOT / "tests/railway_recovery"
sys.path.insert(0, str(RECOVERY))

_spec = importlib.util.spec_from_file_location(
    "vegetation_acceptance", RECOVERY / "vegetation_acceptance.py"
)
va = importlib.util.module_from_spec(_spec)
sys.modules["vegetation_acceptance"] = va
_spec.loader.exec_module(va)
import http_acceptance as core  # noqa: E402

TENANT_A = "00000000-0000-4000-8000-0000000000a1"
TENANT_B = "00000000-0000-4000-8000-0000000000b2"
GOOD_ENV = {
    "RAILWAY_PROJECT_ID": va.PROJECT_ID,
    "RAILWAY_ENVIRONMENT_ID": va.ENVIRONMENT_ID,
    "EXPECTED_FIELD_TRIGGER_SHA256": va.REVIEWED_TRIGGER_DIGEST,
    "RUN_ID": "sahool-vegetation-20261202-01",
    "EXPECTED_JWT_ALGORITHM": "ES256",
    "DATABASE_URL": "postgresql://u:SECRETPW@db.internal/sahool_recovery",
}


def _require():
    return core.Summary().require


# ── pins, Dockerfile ─────────────────────────────────────────────────────────
def test_helper_hashes_pinned_in_code_and_dockerfile():
    for name, digest in va.PINNED_HELPERS.items():
        assert hashlib.sha256((RECOVERY / name).read_bytes()).hexdigest() == digest
    assert len((RECOVERY / "http_acceptance.py").read_bytes()) == 27871
    assert len((RECOVERY / "raster_field_fixture.py").read_bytes()) == 26018
    docker = (ROOT / "deploy/railway/Dockerfile.vegetation-acceptance").read_text(encoding="utf-8")
    for digest in va.PINNED_HELPERS.values():
        assert digest in docker
    va.verify_helper_hashes(_require())


def test_helper_hash_mismatch_fails_closed(tmp_path):
    for name in va.PINNED_HELPERS:
        (tmp_path / name).write_bytes((RECOVERY / name).read_bytes())
    (tmp_path / "http_acceptance.py").write_bytes(b"# changed\n")
    with pytest.raises(core.AcceptanceFailure, match="helper_hash_http_acceptance"):
        va.verify_helper_hashes(_require(), tmp_path)


def test_dockerfile_is_a_least_privilege_one_shot_job():
    docker = (ROOT / "deploy/railway/Dockerfile.vegetation-acceptance").read_text(encoding="utf-8")
    assert re.search(r"^USER acceptance$", docker, re.M)
    assert "EXPOSE" not in docker and "uvicorn" not in docker and "HEALTHCHECK" not in docker
    assert "COPY services/" not in docker and "COPY shared/" not in docker
    pin = re.search(r"asyncpg==([0-9.]+)", docker).group(1)
    assert f"asyncpg=={pin}" in (ROOT / "requirements-irr-f01-test.txt").read_text(encoding="utf-8")
    assert 'CMD ["python", "/opt/acceptance/vegetation_acceptance.py"]' in docker


def test_source_compiles_and_has_no_runtime_imports():
    py_compile.compile(
        str(RECOVERY / "vegetation_acceptance.py"), cfile=str(Path("/tmp/_va.pyc")), doraise=True
    )
    src = (RECOVERY / "vegetation_acceptance.py").read_text(encoding="utf-8")
    for forbidden in ("vegetation_runtime", "import main", "uvicorn", "fastapi", "subprocess"):
        assert forbidden not in src


# ── config fails closed before any I/O ───────────────────────────────────────
def test_valid_config_passes():
    assert va.validate_config(_require(), dict(GOOD_ENV))["run_id"] == GOOD_ENV["RUN_ID"]


@pytest.mark.parametrize(
    ("key", "value", "label"),
    [
        ("RAILWAY_PROJECT_ID", "other", "config_project_id"),
        ("RAILWAY_ENVIRONMENT_ID", "other", "config_environment_id"),
        ("EXPECTED_FIELD_TRIGGER_SHA256", "0" * 64, "config_trigger_digest"),
        ("RUN_ID", "run-1", "config_run_id_prefix"),
        ("RUN_ID", "sahool-vegetation-short", "config_run_id_prefix"),
        ("EXPECTED_JWT_ALGORITHM", "RS256", "config_jwt_algorithm"),
        ("DATABASE_URL", "mysql://x", "config_database_url"),
    ],
)
def test_bad_config_rejected(key, value, label):
    env = {**GOOD_ENV, key: value}
    with pytest.raises(core.AcceptanceFailure, match=label):
        va.validate_config(_require(), env)


def test_missing_config_rejected():
    with pytest.raises(core.AcceptanceFailure):
        va.validate_config(_require(), {})


# ── classification ───────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (424, "NO_PROCESSED_IMAGERY", "ok"),
        (424, "NO_VALIDATED_NDVI_ASSET", "ok"),
        (424, "RASTER_AUTH_FAILURE", "raster_failure_code"),
        (424, "RASTER_DEPENDENCY_UNAVAILABLE", "raster_failure_code"),
        (424, "RASTER_RESPONSE_INVALID", "raster_failure_code"),
        (424, "SOMETHING_NEW", "raster_failure_code"),
        (502, None, "field_owner_unavailable_or_contract"),
        (503, None, "field_owner_unavailable_or_contract"),
        (200, None, "unexpected_success"),
        (404, None, "unexpected_status"),
    ],
)
def test_current_ndvi_classification(status, code, expected):
    body = {"detail": {"code": code}} if code else {"detail": "x"}
    assert va.classify_current_ndvi(status, body) == expected


def test_current_ndvi_malformed_body_never_ok():
    assert va.classify_current_ndvi(424, None) == "raster_failure_code"
    assert (
        va.classify_current_ndvi(424, {"detail": {"code": ["NO_PROCESSED_IMAGERY"]}})
        == "raster_failure_code"
    )


def test_all_fields_schema_helpers():
    ok = {"fields": [{"field_id": "f1", "ndvi": None, "available": False, "real_data": False}]}
    assert va.all_fields_has_field_once(ok, "f1") == 1 and va.unavailable_row_is_honest(ok, "f1")
    dup = {"fields": ok["fields"] * 2}
    assert va.all_fields_has_field_once(dup, "f1") == 2
    assert va.all_fields_has_field_once({"fields": []}, "f1") == 0
    assert va.all_fields_has_field_once("x", "f1") == -1
    fake = {"fields": [{"field_id": "f1", "ndvi": 0.5, "available": True, "real_data": True}]}
    assert not va.unavailable_row_is_honest(fake, "f1")
    assert not va.unavailable_row_is_honest({"fields": []}, "f1")


def test_tamper_keeps_shape_but_changes_signature():
    tok = "aaa.bbb.Cccc"
    out = va.tamper(tok)
    assert out != tok and out.split(".")[:2] == ["aaa", "bbb"]


# ── catalog gate ─────────────────────────────────────────────────────────────
def _catalog():
    return {
        "role": {
            "d": "sahool_recovery",
            "u": "sahool_app",
            "s": False,
            "b": False,
            "rs": "on",
            "rr": "origin",
        },
        "rel": {"oid": 7, "k": "r", "r": True, "f": True, "s": True, "i": True, "u": True},
        "cols": [{"n": n, "name": a, "typ": b, "nn": c} for n, a, b, c in va.EXPECTED_COLUMNS],
        "cons": [{"name": n, "typ": t, "def": d} for (n, t), d in va.EXPECTED_CONSTRAINTS.items()],
        "pols": [
            {
                "name": va.EXPECTED_POLICY[0],
                "cmd": "*",
                "perm": True,
                "roles": ["0"],
                "qual": va.EXPECTED_POLICY[4],
                "chk": va.EXPECTED_POLICY[5],
            }
        ],
        "trg": {"ext": 0, "internal": 0},
    }


class _Tx:
    def __init__(self, conn, readonly=False):
        self.conn, self.readonly, self.depth = conn, readonly, 0

    async def start(self):
        self.depth = self.conn.depth = self.conn.depth + 1
        self.conn.events.append("start")
        if self.depth == 1 and not self.readonly:
            self.conn.snapshot = list(self.conn.rows)

    async def rollback(self):
        self.conn.events.append("rollback")
        if self.depth == 1:
            self.conn.rows = list(self.conn.snapshot)
        self.conn.depth -= 1

    async def commit(self):
        raise AssertionError("probe must never commit")


class FakeConn:
    def __init__(self, cat=None, mode="rls"):
        self.cat, self.mode = cat or _catalog(), mode
        self.rows, self.snapshot, self.depth, self.events, self.tenant = [], [], 0, [], None
        self.drift_after = None  # (inspection_number, mutate) applied once that inspection starts
        self.inspections = 0
        self.insert_attempts = 0

    def transaction(self, readonly=False):
        return _Tx(self, readonly)

    async def fetch(self, sql, *args):
        c = self.cat
        if "pg_roles" in sql:
            self.inspections += 1
            self.events.append("inspect")
            if self.drift_after and self.inspections == self.drift_after[0]:
                self.drift_after[1](c)
            return [c["role"]]
        if "pg_class" in sql:
            return [c["rel"]] if c["rel"] else []
        if "pg_attribute" in sql:
            return c["cols"]
        if "pg_constraint" in sql:
            return c["cons"]
        if "pg_policy" in sql:
            return c["pols"]
        if "pg_trigger" in sql:
            return [c["trg"]]
        raise AssertionError(sql)

    def _visible(self):
        return [r for r in self.rows if r["tenant"] == self.tenant or self.mode == "no_rls_read"]

    async def fetchval(self, sql, *args):
        if "set_config" in sql:
            self.tenant = args[0]
            return args[0]
        return len([r for r in self._visible() if r["ref"] in args or r["field"] in args])

    async def execute(self, sql, *args):
        if sql.startswith("SET LOCAL"):
            self.events.append("set_local")
            return "SET"
        if sql.startswith("LOCK TABLE"):
            assert "ROW EXCLUSIVE MODE" in sql and self.depth >= 1
            self.events.append("lock")
            return "LOCK TABLE"
        if sql.startswith("INSERT"):
            self.insert_attempts += 1
            self.events.append("insert")
            ref, tenant = args[0], args[1]
            if tenant != self.tenant and self.mode == "rls":
                raise _SqlError("42501")
            if tenant != self.tenant and self.mode.startswith("sqlstate_"):
                raise _SqlError(self.mode.split("_", 1)[1])
            if tenant != self.tenant and self.mode == "wrong_sqlstate":
                raise _SqlError("23505")
            self.rows.append({"ref": ref, "tenant": tenant, "field": args[2]})
            return "INSERT 0 1"
        if sql.startswith("UPDATE"):
            return f"UPDATE {len(self._visible())}"
        raise AssertionError(sql)


class _SqlError(Exception):
    def __init__(self, sqlstate):
        super().__init__("SECRET row text")
        self.sqlstate = sqlstate


def test_catalog_gate_accepts_reviewed_v191_catalog():
    out = asyncio.run(va.catalog_gate(FakeConn(), _require()))
    assert out["catalog_columns"] == 10 and out["catalog_policies"] == 1


@pytest.mark.parametrize(
    ("mutate", "label"),
    [
        (lambda c: c["role"].update(s=True), "db_catalog_role_flags"),
        (lambda c: c["role"].update(b=True), "db_catalog_role_flags"),
        (lambda c: c["role"].update(rr="replica"), "db_catalog_row_security"),
        (lambda c: c["rel"].update(f=False), "db_catalog_rls_force"),
        (lambda c: c["rel"].update(k="v"), "db_catalog_table_regular"),
        (lambda c: c["rel"].update(i=False), "db_catalog_grants"),
        (lambda c: c["cols"][2].update(typ="integer"), "db_catalog_columns_exact"),
        (lambda c: c["cols"][6].update(nn=True), "db_catalog_columns_exact"),
        (lambda c: c["cons"].pop(), "db_catalog_constraints_exact"),
        (
            lambda c: c["pols"].append(dict(c["pols"][0], name="extra", perm=True)),
            "db_catalog_policy_exact",
        ),
        (lambda c: c["pols"][0].update(qual="true"), "db_catalog_policy_exact"),
        (lambda c: c["pols"][0].update(roles=["16384"]), "db_catalog_policy_exact"),
        (lambda c: c["trg"].update(ext=1), "db_catalog_no_triggers"),
        (lambda c: c["trg"].update(internal=1), "db_catalog_no_triggers"),
    ],
)
def test_catalog_drift_fails_closed(mutate, label):
    cat = _catalog()
    mutate(cat)
    with pytest.raises(core.AcceptanceFailure, match=label):
        asyncio.run(va.catalog_gate(FakeConn(cat), _require()))


# ── RLS probe: rolled back always ────────────────────────────────────────────
def _probe(conn):
    return asyncio.run(va.rls_probe(conn, _require(), TENANT_A, TENANT_B, "fld_syn_x" * 2, "tag"))


def test_rls_probe_passes_and_rolls_back_everything():
    conn = FakeConn()
    out = _probe(conn)
    assert out["rls_probe_rows_persisted"] == 0 and conn.rows == []
    assert conn.events.count("rollback") >= 2  # savepoint + outer (+ read-only check)


@pytest.mark.parametrize("state", ["23505", "57014", "55P03", "40001", "23514"])
def test_other_sqlstates_are_never_rls_denial_success(state):
    conn = FakeConn(mode="sqlstate_" + state)
    with pytest.raises(core.AcceptanceFailure, match="db_probe_cross_tenant_insert_sqlstate"):
        _probe(conn)
    assert conn.rows == [] and conn.depth == 0


def test_probe_orders_timeouts_lock_full_inspection_then_insert():
    conn = FakeConn()
    _probe(conn)
    ev = conn.events
    first_insert = ev.index("insert")
    assert ev.index("set_local") < ev.index("lock") < first_insert
    # the re-inspection under the lock is the one immediately before the first INSERT
    assert [e for e in ev[:first_insert] if e in ("inspect", "lock")][-2:] == ["lock", "inspect"]
    assert conn.inspections == 1  # probe alone: exactly one locked inspection


def test_initial_gate_runs_in_read_only_transaction_and_is_not_nested():
    conn = FakeConn()
    asyncio.run(va.catalog_gate(conn, _require()))
    assert conn.events == ["start", "inspect", "rollback"] and conn.depth == 0


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: c["trg"].update(internal=1),
        lambda c: c["trg"].update(ext=1),
        lambda c: c["rel"].update(f=False),
        lambda c: c["pols"][0].update(qual="true"),
        lambda c: c["role"].update(u="someone_else"),
        lambda c: c["cols"].pop(),
    ],
)
def test_drift_after_initial_gate_means_zero_inserts_and_rollback(mutate):
    conn = FakeConn()
    asyncio.run(va.catalog_gate(conn, _require()))  # initial gate passes on a clean catalog
    conn.events.clear()
    conn.inspections = 0
    conn.drift_after = (1, mutate)  # catalog changes before the locked re-inspection
    with pytest.raises(core.AcceptanceFailure):
        _probe(conn)
    assert conn.insert_attempts == 0 and "insert" not in conn.events
    assert conn.events.count("start") == conn.events.count("rollback") and conn.depth == 0
    assert conn.rows == []


def test_lock_failure_aborts_before_any_insert():
    conn = FakeConn()
    real = conn.execute

    async def boom(sql, *a):
        if sql.startswith("LOCK TABLE"):
            raise _SqlError("55P03")
        return await real(sql, *a)

    conn.execute = boom
    with pytest.raises(core.AcceptanceFailure, match="db_probe_table_lock"):
        _probe(conn)
    assert conn.insert_attempts == 0 and conn.depth == 0


@pytest.mark.parametrize(
    ("mode", "label"),
    [
        ("no_rls_read", "db_probe_other_tenant_cannot_read"),
        ("wrong_sqlstate", "db_probe_cross_tenant_insert_sqlstate"),
        ("insert_allowed", "db_probe_cross_tenant_insert_rejected"),
    ],
)
def test_rls_probe_wrong_outcomes_fail_but_still_roll_back(mode, label):
    conn = FakeConn(mode=mode)
    with pytest.raises(core.AcceptanceFailure, match=label):
        _probe(conn)
    assert conn.rows == [] and conn.depth == 0


# ── redaction / single JSON ──────────────────────────────────────────────────
def test_main_emits_one_json_with_fixed_labels_and_no_secrets(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["x"])
    for k in list(GOOD_ENV):
        monkeypatch.delenv(k, raising=False)
    for k, v in {**GOOD_ENV, "RAILWAY_PROJECT_ID": "wrong"}.items():
        monkeypatch.setenv(k, v)
    code = va.main()
    out = capsys.readouterr().out
    assert code == 1 and out.count("\n") == 1
    doc = json.loads(out)
    assert doc["schema"] == "sahool-vegetation-acceptance/v1" and doc["status"] == "failed"
    assert doc["error_labels"] == ["config_project_id"]
    assert all(re.fullmatch(r"[a-z][a-z0-9_]{0,95}", e) for e in doc["error_labels"])
    for secret in ("SECRETPW", "postgresql://", "Traceback"):
        assert secret not in out
