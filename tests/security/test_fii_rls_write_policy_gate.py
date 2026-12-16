from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations" / "v192_fii_rls_write_fail_closed.sql"


def test_fii_rls_static_ratchet_passes():
    result = subprocess.run(
        [sys.executable, "scripts/ci/fii_rls_write_policy_gate.py", "--root", str(ROOT)],
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_v192_is_fail_closed_for_both_initial_tables():
    sql = MIGRATION.read_text(encoding="utf-8")
    for table in ("scouting_pins", "prescriptions"):
        assert f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY" in sql
        assert f"CREATE POLICY tenant_isolation ON {table}" in sql
    assert sql.count("WITH CHECK") == 2
    assert "IS NULL\n                OR" not in sql
    assert (
        sql.count("tenant_id::text = NULLIF(current_setting('app.current_tenant', true), '')") == 4
    )


# --- ADR-0040: the v307 lease-owner exemption is exact, file-scoped and cannot go stale ---

GATE = ROOT / "scripts" / "ci" / "fii_rls_write_policy_gate.py"
V307 = ROOT / "migrations" / "v307_r27_owner_write_functions.sql"


def _gate_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("fii_rls_write_policy_gate", GATE)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _run_gate(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(GATE), "--root", str(root)],
        text=True,
        encoding="utf-8",
        capture_output=True,
    )


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    (tmp_path / "migrations").mkdir()
    for name, text in files.items():
        (tmp_path / "migrations" / name).write_text(text, encoding="utf-8")
    return tmp_path


def test_exemption_names_exactly_the_five_lease_owner_policies_in_v307():
    statements = _gate_module().exempt_statements()
    sql = V307.read_text(encoding="utf-8")
    assert len(statements) == len(set(statements)) == 5
    assert all(sql.count(s) == 1 for s in statements)
    assert sql.count("WITH CHECK (true)") == 5
    assert all(" TO sahool_r27_" in s and "_lease_owner USING (true)" in s for s in statements)


def test_another_unconditional_check_in_v307_still_fails(tmp_path: Path):
    extra = "CREATE POLICY x ON public.t FOR UPDATE TO sahool_app USING (true) WITH CHECK (true);\n"
    root = _tree(tmp_path, {V307.name: V307.read_text(encoding="utf-8") + extra})
    result = _run_gate(root)
    assert result.returncode == 1
    assert f"migrations/{V307.name}: unconditional WITH CHECK" in result.stdout


def test_an_exempt_statement_in_another_migration_still_fails(tmp_path: Path):
    statement = _gate_module().exempt_statements()[0]
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_copy.sql": statement + "\n"},
    )
    result = _run_gate(root)
    assert result.returncode == 1
    assert "migrations/v999_copy.sql: unconditional WITH CHECK" in result.stdout


def test_a_missing_exempt_statement_fails_so_the_exemption_cannot_outlive_it(tmp_path: Path):
    statement = _gate_module().exempt_statements()[2]
    root = _tree(tmp_path, {V307.name: V307.read_text(encoding="utf-8").replace(statement, "")})
    result = _run_gate(root)
    assert result.returncode == 1
    assert "exempt lease-owner policy not present exactly once" in result.stdout
