import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
P = ROOT / "database-audit/generated/database_contract_graph.json"
MARKET_MCP_TABLES = {
    "market_analytics_snapshots",
    "market_price_history",
    "market_procurement_items",
    "market_procurement_orders",
    "market_products",
    "market_suppliers",
}


def load():
    return json.loads(P.read_text(encoding="utf-8"))


def test_database_contract_is_static_only():
    d = load()
    assert d["summary"]["runtime_verified"] is False
    assert d["summary"]["production_certified"] is False


def test_manifest_has_no_missing_files_or_duplicates():
    d = load()
    assert d["manifest"]["missing"] == []
    assert len(d["manifest"]["entries"]) == len(set(d["manifest"]["entries"]))


def test_tables_are_unique_and_sorted():
    d = load()
    names = [x["table"] for x in d["tables"]]
    assert names == sorted(names)
    assert len(names) == len(set(names))


def test_market_mcp_rls_is_visible_to_static_governance():
    rows = {row["table"]: row for row in load()["tables"]}
    assert MARKET_MCP_TABLES <= rows.keys()
    for table in MARKET_MCP_TABLES:
        row = rows[table]
        assert row["rls_enabled"] is True
        assert row["rls_forced"] is True
        assert row["policy_count"] >= 1
        assert row["write_policy_with_check"] is True
        assert row["tenant_rls_gap"] is False


def test_database_contract_drift_gate():
    subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci/database_contract_graph.py"), "--check"],
        cwd=ROOT,
        check=True,
    )


def test_rls_and_migration_guards():
    subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci/rls_policy_guard.py"), "--check"],
        cwd=ROOT,
        check=True,
    )
    subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci/migration_graph_guard.py"), "--check"],
        cwd=ROOT,
        check=True,
    )


# ── SQL comments are not DDL ─────────────────────────────────────────────────


def _strip():
    sys.path.insert(0, str(ROOT / "scripts" / "ci"))
    from database_contract_graph import strip_sql_comments

    return strip_sql_comments


def _scan():
    sys.path.insert(0, str(ROOT / "scripts" / "ci"))
    from database_contract_graph import scan

    return scan()


def test_a_commented_create_table_is_not_a_table():
    # v36_alerts.sql: an Arabic word after IF NOT EXISTS made the regex take "IF" as the name.
    # A fresh scan of migrations/, not the committed JSON: the generated file only changes
    # when someone regenerates it, so reading it would not catch a regression in the scanner.
    names = {x["table"] for x in _scan()["tables"]}
    assert "if" not in names
    assert "alerts" in names


def test_a_lone_apostrophe_in_dollar_quoted_text_does_not_hide_later_sql():
    # A literal apostrophe in dollar-quoted text used to open a single-quoted string that
    # never closed, so every later comment stayed and every later statement was hidden.
    strip = _strip()
    text = "COMMENT ON TABLE t IS $$ it's a table $$; -- gone\nCREATE TABLE real_t (id int);\n"
    out = strip(text)
    assert "gone" not in out
    assert "CREATE TABLE real_t (id int);" in out
    tagged = strip("COMMENT ON TABLE t IS $doc$ farmer's note $doc$; /* gone */ SELECT 1;")
    assert "gone" not in tagged and "SELECT 1;" in tagged
    assert len(out) == len(text) and out.count("\n") == text.count("\n")


def test_a_real_string_inside_a_dollar_body_is_still_a_string():
    strip = _strip()
    body = strip("DO $fn$ BEGIN RAISE NOTICE 'don''t -- kept'; END $fn$; -- gone\n")
    assert "'don''t -- kept'" in body
    assert "gone" not in body


def test_comment_stripping_keeps_statements_strings_and_dollar_bodies():
    strip = _strip()
    assert "CREATE TABLE" not in strip("-- CREATE TABLE IF NOT EXISTS لا يُغيّر\n")
    assert strip("SELECT '-- kept', 'it''s'; -- gone\n").startswith("SELECT '-- kept', 'it''s';")
    assert "gone" not in strip("SELECT 1; -- gone\n")
    assert strip("A /* x /* nested */ y */ B").split() == ["A", "B"]
    body = strip("DO $$ BEGIN -- note\n EXECUTE 'CREATE INDEX -- kept'; END $$;")
    assert "note" not in body and "'CREATE INDEX -- kept'" in body
    assert strip(r"SELECT E'a\'-- kept'; -- gone").startswith(r"SELECT E'a\'-- kept';")
    assert strip('SELECT "col--name" -- gone').startswith('SELECT "col--name"')


def test_comment_stripping_keeps_line_numbers():
    strip = _strip()
    text = "-- one\n/* two\nthree */\nCREATE TABLE t (id int);\n"
    out = strip(text)
    assert len(out) == len(text)
    assert out.count("\n") == text.count("\n")
    assert out.splitlines()[3] == "CREATE TABLE t (id int);"


def test_created_in_follows_manifest_order_not_file_name_order():
    """DB-NAME-01 (audit 2026-12-04): a name sort put v104_* before v53_*, so field_state
    was recorded as created in v104 although v53 creates it first in MANIFEST order."""
    rows = {row["table"]: row for row in load()["tables"]}
    assert rows["field_state"]["created_in"] == "v53_field_state_projection.sql"
    for row in rows.values():
        if row["created_in"] and row["manifest_position"] is not None:
            assert row["created_in"].endswith(".sql")


def _fixture_scan(tmp_path, monkeypatch, files, manifest):
    sys.path.insert(0, str(ROOT / "scripts" / "ci"))
    import database_contract_graph as mod

    migrations = tmp_path / "migrations"
    migrations.mkdir()
    for name, text in files.items():
        (migrations / name).write_text(text, encoding="utf-8")
    (migrations / "MANIFEST.txt").write_text("\n".join(manifest) + "\n", encoding="utf-8")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "MIG", migrations)
    return mod.scan()


def test_tenant_columns_added_after_creation_are_visible_in_current_projection():
    rows = {r["table"]: r for r in _scan()["tables"]}
    for table, source in (
        ("audit_log", "v87_audit_log_tenant.sql"),
        ("review_decisions", "v183_decision_lineage_integrity_hardening.sql"),
    ):
        assert rows[table]["has_tenant_id"] is True
        assert rows[table]["has_tenant_id_at_creation"] is False
        assert any(
            e["source"] == source and e["action"] == "add"
            for e in rows[table]["tenant_column_history"]
        )
    assert rows["field_state"]["created_in"] == "v53_field_state_projection.sql"


def test_tenant_column_projection_follows_alter_add_drop_and_manifest_order(tmp_path, monkeypatch):
    data = _fixture_scan(
        tmp_path,
        monkeypatch,
        {
            "v2_create.sql": "CREATE TABLE audit_log (id int); CREATE TABLE removed (tenant_id text);",
            "v10_add.sql": """ALTER TABLE ONLY public."audit_log"
            ADD COLUMN note TEXT DEFAULT 'tenant_id',
            ADD COLUMN IF NOT EXISTS "tenant_id" UUID;
            ALTER TABLE removed DROP COLUMN IF EXISTS tenant_id;""",
        },
        ["v2_create.sql", "v10_add.sql"],
    )
    rows = {r["table"]: r for r in data["tables"]}
    assert rows["audit_log"]["has_tenant_id"] is True
    assert rows["audit_log"]["has_tenant_id_at_creation"] is False
    assert rows["removed"]["has_tenant_id"] is False
    assert rows["removed"]["has_tenant_id_at_creation"] is True


def test_recreated_policy_replaces_its_old_write_check_and_dropped_policy_is_absent(
    tmp_path, monkeypatch
):
    data = _fixture_scan(
        tmp_path,
        monkeypatch,
        {
            "v2.sql": """CREATE TABLE t (tenant_id text);
            CREATE POLICY retained ON t USING (true) WITH CHECK (true);
            CREATE POLICY removed ON t USING (true);""",
            "v10.sql": """DROP POLICY IF EXISTS retained ON public."t";
            CREATE POLICY retained ON public."t" USING (true);
            DROP POLICY removed ON t;""",
        },
        ["v2.sql", "v10.sql"],
    )
    (row,) = data["tables"]
    assert row["surviving_policy_count"] == 1
    assert row["policy_declaration_count"] == 3
    assert row["write_policy_with_check"] is False
    assert [(p["name"], p["source"]) for p in data["surviving_policies"]] == [
        ("retained", "v10.sql")
    ]
    assert data["summary"]["policy_declarations"] == 3
    assert data["summary"]["surviving_policies"] == 1


def test_unlisted_and_down_sql_are_census_only_not_projected_migration_effects(
    tmp_path, monkeypatch
):
    data = _fixture_scan(
        tmp_path,
        monkeypatch,
        {
            "v1.sql": """CREATE TABLE t (tenant_id text);
            CREATE POLICY retained ON t USING (true);""",
            "v2_unlisted.sql": "CREATE POLICY future ON t USING (true);",
            "v1.down.sql": "DROP POLICY retained ON t; ALTER TABLE t DROP COLUMN tenant_id;",
        },
        ["v1.sql"],
    )
    (row,) = data["tables"]
    assert row["has_tenant_id"] is True
    assert row["surviving_policy_count"] == 1
    assert [p["name"] for p in data["surviving_policies"]] == ["retained"]
    assert data["projection"]["ordered_sources"] == ["v1.sql"]
    assert data["projection"]["excluded_sources"] == ["v1.down.sql", "v2_unlisted.sql"]


def test_rls_disable_and_no_force_replace_prior_enable_and_force(tmp_path, monkeypatch):
    data = _fixture_scan(
        tmp_path,
        monkeypatch,
        {
            "v1.sql": """CREATE TABLE t (tenant_id text);
            ALTER TABLE t ENABLE ROW LEVEL SECURITY;
            ALTER TABLE t FORCE ROW LEVEL SECURITY;
            ALTER TABLE t DISABLE ROW LEVEL SECURITY;
            ALTER TABLE t NO FORCE ROW LEVEL SECURITY;""",
        },
        ["v1.sql"],
    )
    (row,) = data["tables"]
    assert row["rls_enabled"] is False
    assert row["rls_forced"] is False
    assert row["tenant_rls_gap"] is True


def test_sql_literals_are_not_ddl_and_procedural_projection_remains_static(tmp_path, monkeypatch):
    data = _fixture_scan(
        tmp_path,
        monkeypatch,
        {
            "v1.sql": """CREATE TABLE t (id int, note text DEFAULT 'tenant_id');
            CREATE POLICY kept ON t USING (true);
            SELECT 'DROP POLICY kept ON t; CREATE TABLE ghost (tenant_id text);';
            COMMENT ON TABLE t IS $doc$ DROP POLICY kept ON t; $doc$;
            DO $$ BEGIN ALTER TABLE t ADD COLUMN tenant_id text; END $$;""",
        },
        ["v1.sql"],
    )
    (row,) = data["tables"]
    assert row["table"] == "t"
    assert row["has_tenant_id_at_creation"] is False
    assert row["has_tenant_id"] is True
    assert row["surviving_policy_count"] == 1
    assert data["summary"]["runtime_verified"] is False
    assert data["summary"]["production_certified"] is False
    assert data["projection"]["complete_schema_replay"] is False


def test_tenant_column_declarations_from_manifest_alter_are_visible():
    rows = {r["table"]: r for r in _scan()["tables"]}
    for table, migration in {
        "audit_log": "v87_audit_log_tenant.sql",
        "review_decisions": "v183_decision_lineage_integrity_hardening.sql",
    }.items():
        assert rows[table]["has_tenant_id_at_initial_create"] is False
        assert rows[table]["has_tenant_id"] is True
        assert migration in rows[table]["tenant_id_add_declarations"]


def test_policy_count_declares_historical_semantics():
    data = load()
    assert data["metric_semantics"]["policy_count"] == "historical_create_policy_declaration_count"
    assert data["metric_semantics"]["has_tenant_id"] == "static_manifest_create_add_drop_projection"
    for row in data["tables"]:
        assert row["policy_count"] == sum(p["table"] == row["table"] for p in data["policies"])
