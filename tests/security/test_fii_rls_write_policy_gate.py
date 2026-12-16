from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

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


def test_a_duplicate_exempt_statement_in_v307_fails_the_presence_check(tmp_path: Path):
    statement = _gate_module().exempt_statements()[1]
    root = _tree(tmp_path, {V307.name: V307.read_text(encoding="utf-8") + statement + "\n"})
    result = _run_gate(root)
    assert result.returncode == 1
    assert f"exempt lease-owner policy not present exactly once: {statement}" in result.stdout


def test_an_r27_role_policy_on_a_table_v307_does_not_name_still_fails(tmp_path: Path):
    extra = (
        "CREATE POLICY sahool_r27_model_lease_owner_update ON public.fields FOR UPDATE "
        "TO sahool_r27_model_lease_owner USING (true) WITH CHECK (true);\n"
    )
    root = _tree(tmp_path, {V307.name: V307.read_text(encoding="utf-8") + extra})
    result = _run_gate(root)
    assert result.returncode == 1
    assert f"migrations/{V307.name}: unconditional WITH CHECK" in result.stdout
    assert "not present exactly once" not in result.stdout


# --- An UPDATE or ALL policy without WITH CHECK uses USING as its check (PostgreSQL docs) ---

USING_ONLY = "unconditional USING without WITH CHECK on a write policy"


@pytest.mark.parametrize(
    "policy",
    [
        "CREATE POLICY p ON public.t FOR UPDATE TO sahool_app USING (true);",
        "CREATE POLICY p ON public.t FOR ALL TO sahool_app USING (true);",
        "CREATE POLICY p ON public.t TO sahool_app USING (true);",
        "CREATE POLICY p ON public.t\n    FOR UPDATE\n    USING ( (TRUE) );",
        "CREATE POLICY p ON public.t FOR UPDATE USING (1 = 1);",
        "CREATE POLICY sahool_r27_model_lease_owner_update ON public.fields FOR UPDATE "
        "TO sahool_r27_model_lease_owner USING (true);",
    ],
)
def test_an_unconditional_using_on_a_write_policy_without_with_check_fails(
    tmp_path: Path, policy: str
):
    v307 = V307.read_text(encoding="utf-8")
    if "sahool_r27" in policy:  # an R27 role on a table the exemption does not name
        name, files = V307.name, {V307.name: v307 + policy + "\n"}
    else:
        name, files = "v999_using_only.sql", {V307.name: v307, "v999_using_only.sql": policy}
    root = _tree(tmp_path, files)
    result = _run_gate(root)
    assert result.returncode == 1
    assert f"migrations/{name}: {USING_ONLY}" in result.stdout


@pytest.mark.parametrize(
    "policy",
    [
        "CREATE POLICY p ON public.t FOR SELECT TO sahool_app USING (true);",
        "CREATE POLICY p ON public.t FOR DELETE TO sahool_app USING (tenant_id = x);",
        "CREATE POLICY p ON public.t FOR UPDATE USING (tenant_id::text = "
        "NULLIF(current_setting('app.current_tenant', true), ''));",
        "CREATE POLICY p ON public.t FOR UPDATE USING (true) WITH CHECK (tenant_id = x);",
    ],
)
def test_a_read_or_conditional_policy_is_not_an_unconditional_write(tmp_path: Path, policy: str):
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_ok.sql": policy + "\n"},
    )
    result = _run_gate(root)
    assert result.returncode == 0, result.stdout


# --- A trivially-true check is unconditional whatever its spelling ---


@pytest.mark.parametrize(
    "check",
    [
        "(TRUE)",
        "( True )",
        "((true))",
        "(\n  true\n)",
        "(1=1)",
        "(1 = 1)",
        "('t')",
        "('t'::bool)",
        "('true'::boolean)",
        "('on'::BOOLEAN)",
        "(true::boolean)",
        "(NOT FALSE)",
        "(true OR tenant_id = x)",
        "(tenant_id = x OR (1 = 1))",
        "(note = ')' OR true)",
    ],
)
def test_a_trivially_true_with_check_fails(tmp_path: Path, check: str):
    policy = f"CREATE POLICY p ON public.t FOR INSERT TO sahool_app WITH CHECK {check};\n"
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_check.sql": policy},
    )
    result = _run_gate(root)
    assert result.returncode == 1
    assert "migrations/v999_check.sql: unconditional WITH CHECK" in result.stdout


@pytest.mark.parametrize(
    "check",
    [
        "(tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''))",
        "(true_flag)",
        "(is_true(x))",
        "(note = 'true')",
        "(1 = 2)",
        "(tenant_id = x OR owner_id = y)",
        "(orders_ok OR torn)",
        "(status <> 'or' OR status = 'true')",
        "(major1 = 1)",
    ],
)
def test_a_real_condition_is_not_mistaken_for_true(check: str):
    assert _gate_module().trivially_true(check[1:-1]) is False
